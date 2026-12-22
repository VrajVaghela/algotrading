"""Research API. Only a frozen, owner-scoped snapshot may cross the holdout boundary."""

import json
from datetime import datetime

from flask import Blueprint, g, jsonify, request
from werkzeug.exceptions import NotFound, Unauthorized

from .. import limits
from ..data.panel import load_panel, validate_symbols
from ..db import ResearchHoldout, ResearchTrial, StrategyRecord, Watchlist
from ..dsl import validate_spec
from ..library import get_builtin
from ..marketdata.base import MarketDataError
from ..research.momentum_scan import report as momentum_diagnostics
from ..research.objectives import score
from ..research.robustness import (
    add_trial,
    canonical,
    development,
    digest,
    family_hash,
    lock_dataset,
    restore,
    sensitivity_grid,
    trial_summary,
)
from ..research.significance import significance
from ..research.walkforward import evaluate, run_folds
from ..risk import merge_risk_into_spec
from ..stats.cointegration import johansen_report, pair_report
from ..stats.kalman import kalman_report
from ..web import auth_required, json_error, optional_auth, rate_limited
from .analytics_routes import save_research
from .forecast_routes import daily_panel
from .portfolio_routes import _prefix_cutoff

research_bp = Blueprint("research", __name__, url_prefix="/research")


@research_bp.errorhandler(NotFound)
@research_bp.errorhandler(Unauthorized)
def lookup_error(exc):
    return json_error(exc.description, exc.code)


def research_spec(data):
    from ..routes import _resolve_spec

    if "strategy_id" in data:
        if not g.user:
            raise Unauthorized("Authentication required")
        if type(data["strategy_id"]) is not int:
            raise ValueError("Expected a strategy ID")
        owned = g.db.query(StrategyRecord).filter_by(user_id=g.user.id, id=data["strategy_id"]).first()
        if not owned:
            raise NotFound("Strategy not found")
        spec = validate_spec(owned.spec())
    else:
        spec = _resolve_spec(g.db, data, g.user)
    if data.get("risk"):
        spec = validate_spec(merge_risk_into_spec(spec, data["risk"]))
    return spec


def research_inputs(data):
    from ..routes import _load_frame_for_request

    spec = research_spec(data)
    df, meta = _load_frame_for_request(data, spec)
    execution = dict(initial_capital=float(data.get("initial_capital", 100000)),
                     commission=float(data.get("commission", .001)),
                     slippage=float(data.get("slippage", .0005)),
                     half_spread=data.get("half_spread"),
                     request_timeframe=data.get("timeframe"), cadence_meta=meta)
    lock = None
    if g.user:
        lock = lock_dataset(g.db, g.user.id, spec, df)
        df = restore(lock).iloc[:lock.cutoff].copy()
    return spec, df, execution, lock


def lock_info(lock):
    frame = restore(lock)
    return {"id": lock.id, "state": lock.state, "cutoff": lock.cutoff,
            "first_date": frame.date.iat[lock.cutoff].isoformat(),
            "last_date": frame.date.iat[-1].isoformat(), "chosen_spec_hash": lock.chosen_spec_hash}


def freeze(lock, chosen, execution, objective, penalty):
    # Only the first successful selection can nominate a test. Later grids
    # accumulate trials but cannot change the nominated spec or execution.
    frozen = canonical(dict(spec=chosen, execution=execution, objective=objective, penalty=penalty))
    g.db.query(ResearchHoldout).filter_by(id=lock.id, user_id=g.user.id, frozen_json=None).update(
        dict(frozen_json=frozen, chosen_spec_hash=digest(chosen)), synchronize_session=False)
    g.db.commit()
    return lock_info(lock)


@research_bp.post("/walk-forward-v2")
@optional_auth
@rate_limited
@limits.bounded
def walk_forward_v2():
    data = request.get_json()
    if not isinstance(data, dict):
        return json_error("Expected a JSON object")
    try:
        spec, df, execution, lock = research_inputs(data)
        objective = data.get("objective", "net_sr")
        penalty = float(data.get("penalty", 1))

        def record(row):
            if lock:
                add_trial(g.db, g.user.id, lock.family_hash, lock.dataset_id, "walk_forward",
                          objective, row)

        try:
            result = run_folds(df, spec, folds=data.get("folds", 3), train_bars=data.get("train_bars", 252),
                               mode=data.get("mode", "rolling"), param_grid=data.get("param_grid"),
                               objective=objective, penalty=penalty, record=record, **execution)
        finally:
            if lock:
                g.db.commit()  # Preserve failures, even if a whole fold was invalid.
        result["holdout"] = None
        if lock:
            chosen = result["windows"][-1]["spec_used"]
            result["holdout"] = freeze(lock, chosen, execution, objective, penalty)
            result.update(trial_summary(g.db, g.user.id, lock.family_hash))
            result["run_id"] = save_research("walk_forward", spec, data, result)
        return jsonify(success=True, **result)
    except (ValueError, KeyError, TypeError, MarketDataError) as exc:
        return json_error(exc)


def _robustness(kind):
    data = request.get_json()
    if not isinstance(data, dict):
        return json_error("Expected a JSON object")
    try:
        spec, df, execution, lock = research_inputs(data)
        objective = data.get("objective", "net_sr") if kind == "sensitivity" else "net_sr"

        def record(row):
            if lock:
                add_trial(g.db, g.user.id, lock.family_hash, lock.dataset_id, kind, objective, row)

        if kind == "significance":
            keys = ("draws", "seed", "block_length", "nulls", "annual_rate", "financing")
            options = {key: data[key] for key in keys if key in data}
            result = significance(df, spec, **options, **execution)
            record({"params": options, "objective_value": result["gaussian"]["annual_sr"]})
        else:
            try:
                result = sensitivity_grid(
                    df, spec, data.get("param_grid"), train_bars=data.get("train_bars"),
                    selection=data.get("selection", "best"), ensemble=data.get("ensemble", False),
                    objective=objective, penalty=float(data.get("penalty", 1)), record=record, **execution)
            finally:
                if lock:
                    g.db.commit()
        limits.remaining()
        result["holdout"] = lock_info(lock) if lock else None
        if lock:
            g.db.flush()
            result.update(trial_summary(g.db, g.user.id, lock.family_hash))
            result["run_id"] = save_research(kind, spec, data, result)
        return jsonify(success=True, **result)
    except (ValueError, TypeError, KeyError, OverflowError, MarketDataError) as exc:
        return json_error(exc)


@research_bp.post("/significance")
@optional_auth
@rate_limited
@limits.bounded
def api_significance():
    return _robustness("significance")


@research_bp.post("/sensitivity")
@optional_auth
@rate_limited
@limits.bounded
def api_sensitivity():
    return _robustness("sensitivity")


def lab_panel(data, count):
    if len(data.keys() & {"symbol", "symbols", "watchlist_id"}) > 1:
        raise ValueError("Use one symbol selection")
    spec = research_spec(data) if data.keys() & {"strategy_id", "spec", "builtin_id"} else None
    universe = (spec or {}).get("universe", {})
    names = data.get("symbols", universe.get("symbols"))
    if "symbol" in data:
        names = [data["symbol"]]
    if "watchlist_id" in data:
        if not g.user:
            raise Unauthorized("Authentication required")
        if type(data["watchlist_id"]) is not int:
            raise ValueError("Expected a watchlist ID")
        watch = g.db.query(Watchlist).filter_by(user_id=g.user.id, id=data["watchlist_id"]).first()
        if not watch:
            raise NotFound("Watchlist not found")
        names = watch.symbols()
    names = validate_symbols(names)
    if count is None and not 2 <= len(names) <= 12:
        raise ValueError("Johansen requires two to twelve instruments")
    if count is not None and len(names) != count:
        raise ValueError(f"Expected {count} distinct instrument(s)")
    selectors = {"timeframe": universe.get("timeframe", "1d"), **data}
    return daily_panel(selectors, names, 1), spec


def lab_inputs(data, count):
    panel, spec = lab_panel(data, count)
    names = panel.symbols
    if g.user:
        frames, ends = {}, []
        for name in names:
            frame = panel.frame(name)
            allowed, dataset = development(g.db, g.user, frame, [spec] if spec else [])
            if len(allowed) == len(frame):
                cutoff = _prefix_cutoff(g.db, g.user, frame)
                if cutoff < len(frame):
                    allowed = frame.iloc[:cutoff].copy()
            if spec:
                if len(allowed) != len(frame):
                    raise ValueError("Reduce the date range to exclude reserved holdout observations")
                add_trial(g.db, g.user.id, family_hash(spec), dataset, "pair_lab", "diagnostic",
                          {"params": {"symbol": name}}, exposed=True)
            elif len(allowed) != len(frame):
                ends.append(allowed.date.iat[-1])
            frames[name] = allowed
        if ends:
            stop = min(ends)
            frames = {
                name: frame.loc[frame.date <= stop].reset_index(drop=True)
                for name, frame in frames.items()
            }
            panel = load_panel(
                names,
                frames=frames,
                lookback=max((len(frame) for frame in frames.values()), default=1),
                timeframe="1d",
            )
    return panel, spec


@research_bp.post("/momentum-scan", defaults={"kind": "momentum_scan"})
@research_bp.post("/regime-report", defaults={"kind": "regime_report"})
@optional_auth
@rate_limited
@limits.bounded
def momentum_report(kind):
    data = request.get_json()
    if not isinstance(data, dict):
        return json_error("Expected a JSON object")
    try:
        panel, supplied = lab_panel(data, 1)
        default = get_builtin("builtin_ts_momentum")["spec"]
        default["universe"]["symbols"] = panel.symbols
        spec = supplied or default
        result = momentum_diagnostics(g.db, g.user, panel, spec, default, kind, data)
        if g.user:
            limits.remaining()
            result["run_id"] = save_research(kind, spec, data, result)
        return jsonify(success=True, **result)
    except (ValueError, TypeError, KeyError, MarketDataError) as exc:
        return json_error(exc)


@research_bp.post("/stationarity", defaults={"method": "adf"})
@research_bp.post("/cointegration", defaults={"method": "cadf"})
@research_bp.post("/kalman", defaults={"method": "kalman"})
@optional_auth
@rate_limited
@limits.bounded
def pair_lab(method):
    data = request.get_json()
    if not isinstance(data, dict):
        return json_error("Expected a JSON object")
    if method == "cadf" and data.get("method") == "johansen":
        method = "johansen"
    if data.get("method", method) != method:
        return json_error(f"Expected a JSON object for {method}")
    lag = data.get("lag")
    horizon = data.get("horizon", 2)
    transform = data.get("transform", "log" if method in ("adf", "cadf") else "levels")
    if lag is not None and (type(lag) is not int or lag < 0):
        return json_error("Expected a nonnegative integer lag or null for AIC")
    if transform not in ("log", "levels") or type(horizon) is not int or horizon < 2:
        return json_error("Choose log or levels and an integer variance-ratio horizon of at least two")
    try:
        if method == "johansen":
            if data.get("det_order", 0) != 0 or (lag is not None and lag > 5):
                return json_error("Use the constant case with zero to five lagged differences")
            panel, spec = lab_inputs(data, None)
            report = johansen_report(panel, 1 if lag is None else lag, data.get("anchor", 0),
                                     transform, data.get("window", 126), data.get("stride", 21))
        elif method == "kalman":
            mode = data.get("mode", "normalized")
            if mode not in ("normalized", "raw") or transform != "levels" or lag is not None:
                return json_error("Kalman requires price levels, normalized or raw, and no lag")
            panel, spec = lab_inputs(data, 2)
            report = kalman_report(panel, mode, data.get("delta", .0001), data.get("ve", .001))
        else:
            panel, spec = lab_inputs(data, 2 if method == "cadf" else 1)
            report = pair_report(panel, transform=transform, lag=lag, horizon=horizon)
        if g.user:
            limits.remaining()
            report["run_id"] = save_research(method, spec or {"symbols": panel.symbols}, data, report)
        return jsonify(success=True, **report)
    except (ValueError, TypeError, KeyError, ArithmeticError, MarketDataError) as exc:
        return json_error(exc)


@research_bp.get("/trials")
@auth_required
def trials():
    query = g.db.query(ResearchTrial).filter_by(user_id=g.user.id)
    if request.args.get("before", type=int):
        query = query.filter(ResearchTrial.id < request.args.get("before", type=int))
    rows = query.order_by(ResearchTrial.id.desc()).limit(100).all()
    return jsonify(success=True, trials=[
        dict(id=r.id, family=r.spec_hash, dataset=r.dataset_id, kind=r.kind, objective=r.objective,
             value=r.value, params=json.loads(r.params_json), error=r.error, oos_used=r.oos_used,
             created_at=r.created_at.isoformat() + "Z") for r in rows])


@research_bp.post("/holdout-test")
@auth_required
@rate_limited
@limits.bounded
def holdout_test():
    data = request.get_json()
    if not isinstance(data, dict) or data.keys() - {"holdout_id", "rerun", "reason"}:
        return json_error("Supply only a holdout_id and optional audited rerun")
    rerun, reason = data.get("rerun", False), data.get("reason", "")
    if (type(data.get("holdout_id")) is not int or type(rerun) is not bool
            or not isinstance(reason, str) or rerun != bool(reason.strip())):
        return json_error("Expected holdout_id and a reason for explicit reruns")
    query = g.db.query(ResearchHoldout).filter_by(user_id=g.user.id, id=data["holdout_id"])
    lock = query.first()
    if not lock:
        return json_error("Holdout not found", 404)
    if not lock.frozen_json:
        return json_error("No frozen selection", 409)
    states = ["used", "contaminated"] if rerun else ["locked"]
    state = "contaminated" if rerun else "used"
    # Claim and result commit together. A second transaction must re-check
    # state after acquiring the write lock; a failed evaluation rolls back.
    if not query.filter(ResearchHoldout.state.in_(states)).update(
            dict(state=state, used_at=datetime.utcnow()), synchronize_session=False):
        return json_error("Holdout already exposed or unavailable", 409)
    frozen = json.loads(lock.frozen_json)
    try:
        frame = restore(lock)
        result = evaluate(frame, frozen["spec"], warmup=lock.cutoff, **frozen["execution"])
        metrics, value = score(result, frozen["objective"], frozen["penalty"])
        limits.remaining()
    except (ValueError, KeyError, TypeError) as exc:
        g.db.rollback()
        return json_error(exc)
    add_trial(g.db, g.user.id, lock.family_hash, lock.dataset_id, "holdout", frozen["objective"],
              {"params": data, "objective_value": value}, exposed=True)
    report = dict(state=state, bars=len(frame)-lock.cutoff, metrics=metrics,
                  chosen_spec_hash=lock.chosen_spec_hash, spec=frozen["spec"])
    report["run_id"] = save_research("holdout", frozen["spec"], data, report)
    return jsonify(success=True, **report)
