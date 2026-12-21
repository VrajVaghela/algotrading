"""Owner-scoped portfolio previews, historical replay and paper inputs."""

import json
from dataclasses import asdict

import pandas as pd
from flask import Blueprint, g, jsonify, request

from .. import limits
from ..analytics.metrics import turnover
from ..analytics.tearsheet import build_tearsheet
from ..data.panel import load_panel, panel_for_request
from ..db import ResearchHoldout, StrategyRecord, Watchlist
from ..dsl import validate_spec
from ..forecast.spec import gap_rule
from ..marketdata.base import MarketDataError
from ..marketdata.service import MarketDataRequest
from ..portfolio.runner import PortfolioSpec, run_portfolio
from ..portfolio.weights import check_portfolio_work, fit_schedule, subsystem_returns
from ..research.robustness import add_trial, development, digest, family_hash, snapshot
from ..strategies.seasonal import SEASONAL, seasonal_report
from ..web import json_error, optional_auth, rate_limited
from .analytics_routes import save_research
from .forecast_routes import daily_panel

portfolio_bp = Blueprint("portfolios", __name__, url_prefix="/portfolios")


def _prefix_cutoff(db, user, frame):
    """Keep the lock when only reserved holdout bars were revised."""
    _, saved = snapshot(frame)
    rows = {bar["date"]: bar for bar in saved["bars"]}
    cutoff = len(frame)
    for lock in db.query(ResearchHoldout).filter_by(user_id=user.id).yield_per(10):
        reserved = json.loads(lock.snapshot_json)["bars"]
        development_bars = reserved[: lock.cutoff]
        if not development_bars or lock.cutoff >= len(reserved):
            continue
        if any(rows.get(bar["date"]) != bar for bar in development_bars):
            continue
        first_holdout = reserved[lock.cutoff]["date"]
        index = next((i for i, bar in enumerate(saved["bars"]) if bar["date"] == first_holdout), None)
        if index:
            cutoff = min(cutoff, index)
    return cutoff


def development_panel(panel, spec):
    """Keep signed-in weight fits on the same owner development bars as forecast preview."""
    if not g.user:
        return panel
    frames, notes, ends = {}, {}, []
    for name in panel.symbols:
        frame = panel.frame(name)
        trimmed, dataset = development(g.db, g.user, frame, [spec] if spec else [])
        if len(trimmed) == len(frame):
            cutoff = _prefix_cutoff(g.db, g.user, frame)
            if cutoff < len(frame):
                trimmed = frame.iloc[:cutoff].copy()
        meta = dict(panel.meta.get(name) or {})
        if dataset:
            meta.update(dataset_id=dataset, development_only=len(trimmed) < len(frame))
        if len(trimmed) < len(frame):
            end = trimmed.date.iat[-1]
            ends.append(end)
            stamp = end.isoformat()
            meta.update(
                bars=len(trimmed),
                as_of=stamp,
                end=stamp,
                warnings=["Locked holdout excluded; development history only."],
            )
        notes[name] = meta
        frames[name] = trimmed
    if not ends:
        for name, meta in notes.items():
            panel.meta[name] = {**(panel.meta.get(name) or {}), **meta}
        return panel
    stop = min(ends)
    frames = {
        name: frame.loc[frame.date <= stop].reset_index(drop=True)
        for name, frame in frames.items()
    }
    for name, frame in frames.items():
        stamp = frame.date.iat[-1].isoformat()
        notes[name].update(bars=len(frame), as_of=stamp, end=stamp, development_only=True)
    rebuilt = load_panel(
        panel.symbols,
        frames=frames,
        lookback=max((len(frame) for frame in frames.values()), default=1),
        timeframe="1d",
    )
    for name, meta in notes.items():
        rebuilt.meta[name] = {**(rebuilt.meta.get(name) or {}), **meta}
    return rebuilt


def portfolio_requested(data, spec):
    return (
        "portfolio" in data
        or "watchlist_id" in data
        or "symbols" in data
        or bool(gap_rule(spec))
        or "forecast" in spec
        and len(spec["universe"]["symbols"]) > 1
    )


class PortfolioAccessError(ValueError):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def portfolio_config(data, spec):
    if data.get("execution_mode", "paper") != "paper":
        raise ValueError("Portfolios support simulation only")
    if gap_rule(spec) and any(data.get(k) for k in ("cron", "schedule", "scheduled", "auto_run")):
        raise ValueError("MIS simulations support manual replay only")
    for key, model in (("strategy_id", StrategyRecord), ("watchlist_id", Watchlist)):
        if key not in data:
            continue
        if not g.user:
            raise PortfolioAccessError("Authentication required", 401)
        if type(data[key]) is not int:
            raise ValueError(f"Invalid {key}")
        record = g.db.query(model).filter_by(user_id=g.user.id, id=data[key]).first()
        if not record:
            raise PortfolioAccessError("Portfolio input not found", 404)
        if key == "watchlist_id":
            if "symbols" in data:
                raise ValueError("Use symbols or a watchlist")
            data = {**data, "symbols": record.symbols()}
    return PortfolioSpec.parse(**{**data, "spec": spec})


def portfolio_panel(data, config):
    intraday = gap_rule(config.spec)
    req = MarketDataRequest.from_mapping({"lookback": 1500 if intraday else 500, **data}, spec=config.spec)
    selector = req.to_meta()
    if intraday:
        if req.timeframe != config.spec["universe"]["timeframe"]:
            raise ValueError("Intraday data must match the selected interval")
        panel = panel_for_request(sorted(config.instruments), req)
        if not panel.index.normalize().has_duplicates:
            raise ValueError("Daily-only observations cannot establish intraday execution")
        for meta in panel.meta.values():
            if "error" in meta:
                error = limits.ProviderUnavailable if meta["status"] == 503 else limits.InsufficientData
                raise error(meta["error"])
    else:
        panel = daily_panel(
            selector, sorted(config.instruments), len(config.spec["forecast"]["rules"]) ** 2
        )
    live = any(meta.get("resolved_source") == "live" for meta in panel.meta.values())
    return panel, {
        "portfolio_request": selector,
        "instruments": panel.meta,
        "timeframe": req.timeframe,
        "resolved_source": "live" if live else "replay",
        "bars": len(panel.index),
    }


def portfolio_report(panel, config):
    result = run_portfolio(panel, config)
    last = result.history[-1]
    initial = config.initial_capital
    curve = pd.DataFrame(result.history)
    speeds = {}
    filled = dict.fromkeys(panel.symbols, 0)
    for fill in result.fills:
        filled[fill["symbol"]] += fill["quantity"]
    for name, check in result.checks.items():
        held = sum(abs(p["positions"][name]) for p in result.history) / len(curve)
        periods = panel.index.normalize().nunique() if gap_rule(config.spec) else len(curve)
        trips = turnover(filled[name], held, periods)
        check["round_trips"] = trips
        cost = check.get("cost_sr")
        drag = trips * cost if trips is not None and cost is not None else None
        if drag is not None and drag > check["annual_budget"]:
            check["warnings"].append("Observed speed exceeds annual cost budget at last review rates")
        speeds[name] = {"turnover": trips, "round_trip_sr": cost, "annual_sr_drag": drag}
    try:
        sheet = build_tearsheet(
            curve,
            initial_capital=initial,
            fills=result.fills,
            meta={
                "symbol": "Portfolio",
                "fill": config.spec["execution"]["fill"],
                "warnings": result.warnings,
                "basis": ", ".join(sorted({m.get("basis", "unknown") for m in panel.meta.values()})),
            },
        )
        sheet["symbols"] = speeds
        analytics = sheet["risk"]
    except ValueError as exc:
        sheet = None
        analytics = {"warning": str(exc)}
    seasonal = config.spec["forecast"]["rules"][0]["type"] in SEASONAL
    return {
        **({"seasonal": seasonal_report(result, config)} if seasonal else {}),
        "portfolio": vars(result),
        "market_data": panel.meta,
        "spec": config.spec,
        "summary": {
            "initial_capital": initial,
            "final_value": last["equity"],
            "total_return_pct": 100 * (last["equity"] / initial - 1),
        },
        "analytics_v2": analytics,
        "tearsheet": sheet,
        "fills": result.fills,
        "trades": result.trades,
        "pending_intent": last["pending_intent"],
        "warnings": result.warnings,
        "equity_curve": curve[["date", "equity", "cash"]].to_dict("records"),
    }


@rate_limited
@limits.bounded
def start_portfolio(data, spec):
    config = portfolio_config(data, spec)
    panel, meta = portfolio_panel(data, config)
    return start_panel(config, panel, meta, strategy_id=data.get("strategy_id"))


def start_panel(config, panel, meta, *, strategy_id=None, portfolio_id=None):
    from ..paper import session_to_dict, start_paper_session

    session = start_paper_session(
        g.db,
        g.user.id,
        panel,
        config.spec,
        strategy_id=strategy_id,
        portfolio_id=portfolio_id,
        initial_capital=config.initial_capital,
        commission=config.commission,
        slippage=config.slippage,
        half_spread=config.half_spread,
        market_meta=meta,
        portfolio=config,
    )
    return jsonify(success=True, session=session_to_dict(session, total_bars=len(panel.index)))


def portfolio_backtest(data, spec):
    config = portfolio_config(data, spec)
    panel, _ = portfolio_panel(data, config)
    report = research_report(panel, config)
    if g.user:
        report["run_id"] = save_research("portfolio_backtest", config.spec, asdict(config), report)
    return jsonify(success=True, **report)


def research_report(panel, config):
    datasets = {}
    if g.user:
        for s in panel.symbols:
            frame = panel.frame(s)
            allowed, datasets[s] = development(g.db, g.user, frame, [config.spec])
            if len(allowed) == len(frame):
                cutoff = _prefix_cutoff(g.db, g.user, frame)
                if cutoff < len(frame):
                    allowed = frame.iloc[:cutoff]
            if len(allowed) != len(frame):
                raise ValueError("Reduce the date range to exclude reserved holdout observations")
    report = portfolio_report(panel, config)
    if g.user:
        limits.remaining()
        add_trial(
            g.db,
            g.user.id,
            family_hash(config.spec),
            digest(datasets),
            "portfolio_backtest",
            "total_return_pct",
            {"params": asdict(config), "objective_value": report["summary"]["total_return_pct"]},
            exposed=True,
        )
    return report


@portfolio_bp.post("/preview-weights")
@optional_auth
@rate_limited
@limits.bounded
def preview_weights():
    from ..routes import _resolve_spec

    data = request.get_json()
    if not isinstance(data, dict):
        return json_error("Expected an object")
    symbols = data.get("symbols")
    if "watchlist_id" in data:
        if not g.user:
            return json_error("Authentication required", 401)
        if "symbols" in data or type(data["watchlist_id"]) is not int:
            return json_error("Use symbols or a watchlist ID")
        watch = g.db.query(Watchlist).filter_by(user_id=g.user.id, id=data["watchlist_id"]).first()
        if not watch:
            return json_error("Watchlist not found", 404)
        symbols = watch.symbols()
    if "strategy_id" in data:
        if not g.user:
            return json_error("Authentication required", 401)
        if (
            type(data["strategy_id"]) is not int
            or not g.db.query(StrategyRecord).filter_by(id=data["strategy_id"], user_id=g.user.id).first()
        ):
            return json_error("Strategy not found", 404)
    try:
        spec = validate_spec(_resolve_spec(g.db, data, g.user))
        if "forecast" not in spec:
            return json_error("Choose a forecast strategy")
        method = data.get("method", "equal")
        seed = data.get("seed", 0)
        if method not in ("equal", "handcrafted", "bootstrap") or type(seed) is not int or seed < 0:
            return json_error("Expected equal, handcrafted or bootstrap and a nonnegative integer seed")
        rules = spec["forecast"]["rules"]
        static = len(rules) == 1 and rules[0]["type"] == "no_rule_long"
        panel = development_panel(daily_panel(data, symbols, len(rules) ** 2), spec)
        check_portfolio_work(panel, method, len(rules))
        net = subsystem_returns(
            panel,
            spec,
            initial_capital=float(data.get("initial_capital", 100000.0)),
            commission=float(data.get("commission", 0.001)),
            slippage=float(data.get("slippage", 0.0005)),
        )
        prices = panel.close.where(panel.tradable).pct_change(fill_method=None)
        fits = fit_schedule(
            net, prices, method=method, seed=seed, static=static, industries=data.get("industries")
        )
        report = {
            "as_of": panel.index[-1],
            "fit": fits[-1],
            "market_data": panel.meta,
            "static": static,
            "spec": spec,
            "seed": seed,
            "industries": data.get("industries", {}),
            "refits": [row for row, date in zip(fits, panel.index) if row["as_of"] == date],
        }
        if g.user:
            limits.remaining()
            report["run_id"] = save_research("portfolio_weights", spec, data, report)
        return jsonify(success=True, **report)
    except (ValueError, TypeError, KeyError, OverflowError, MarketDataError) as exc:
        return json_error(exc)
