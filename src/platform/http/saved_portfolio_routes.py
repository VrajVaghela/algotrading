"""Private portfolio definitions and immutable, reproducible research runs."""

import json
from datetime import UTC, datetime
from functools import wraps

from flask import Blueprint, g, jsonify, request

from .. import limits
from ..db import PaperSession, Portfolio, PortfolioRun, StrategyRecord, Watchlist
from ..marketdata.base import MarketDataError
from ..marketdata.service import MarketDataRequest
from ..portfolio.snapshots import freeze, restore
from ..portfolio.spec import PortfolioSpec
from ..research.robustness import canonical
from ..sizing import normalize_timeframe
from ..web import auth_required, json_error, rate_limited
from .portfolio_routes import (
    PortfolioAccessError,
    portfolio_config,
    portfolio_panel,
    research_report,
    start_panel,
)

saved_bp = Blueprint("saved_portfolios", __name__)
SELECTORS = {"source", "provider", "lookback", "start", "end", "timeframe", "adjusted"}


def validated(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (TypeError, ValueError, KeyError, OverflowError, MarketDataError) as exc:
            return json_error(exc)

    return wrapper


def _body():
    data = request.get_json() if request.data else {}
    if not isinstance(data, dict):
        raise TypeError("Expected a JSON object")
    return data


def _owned(pid):
    if type(pid) is not int:
        raise TypeError("Expected portfolio ID")
    row = g.db.query(Portfolio).filter_by(id=pid, user_id=g.user.id, deleted_at=None).first()
    if not row:
        raise PortfolioAccessError("Portfolio not found", 404)
    return row


def _lock(row):
    # A conditional write serializes starts/deletes on SQLite and PostgreSQL.
    # Do this after fetching bars so we never hold a write lock over the network.
    matched = (
        g.db.query(Portfolio)
        .filter_by(id=row.id, user_id=g.user.id, deleted_at=None, spec_json=row.spec_json)
        .update({Portfolio.updated_at: Portfolio.updated_at}, synchronize_session=False)
    )
    if not matched:
        raise PortfolioAccessError("Portfolio changed; reload before continuing", 409)


def _view(row):
    return {"id": row.id, "name": row.name, "request": json.loads(row.spec_json)}


def _selector(data):
    req = MarketDataRequest.from_mapping({"lookback": 500, "source": "yahoo", **data})
    if normalize_timeframe(req.timeframe) != "1d":
        raise ValueError("Use daily bars for portfolios")
    return {k: v for k, v in req.to_meta().items() if k in SELECTORS}


def _save(data, row=None):
    from ..routes import _resolve_spec

    if (
        data.keys()
        - SELECTORS
        - {
            "name",
            "symbols",
            "spec",
            "builtin_id",
            "strategy_id",
            "portfolio",
            "watchlist_id",
            "initial_capital",
            "commission",
            "slippage",
            "half_spread",
            "execution_mode",
        }
    ):
        raise ValueError("Unknown portfolio field")
    name = data.get("name", row.name if row else "")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
        raise ValueError("Supply a portfolio name of up to 120 characters")
    if sum(k in data for k in ("spec", "builtin_id", "strategy_id")) != 1:
        raise ValueError("Choose exactly one forecast system")
    if "strategy_id" in data and (
        type(data["strategy_id"]) is not int
        or not g.db.query(StrategyRecord).filter_by(id=data["strategy_id"], user_id=g.user.id).first()
    ):
        raise PortfolioAccessError("Strategy not found", 404)
    cfg = portfolio_config(data, _resolve_spec(g.db, data, g.user))
    selector = _selector(data)
    if len(cfg.instruments) > 1 and (
        selector["source"] in ("csv", "historical", "replay") or selector["provider"] == "csv"
    ):
        raise ValueError("A multi-symbol portfolio needs independent instruments")
    # Materialize strategy/watchlist references so later edits cannot change this definition.
    options = {
        "method": cfg.method,
        "seed": cfg.seed,
        "preset": cfg.preset,
        "idm": cfg.idm,
        "holidays": cfg.holidays,
        "expected_sr": cfg.expected_sr,
        "instruments": [cfg.instruments[s] for s in sorted(cfg.instruments)],
    }
    if cfg.weights:
        options["weights"] = cfg.weights
    if row is None:
        row = Portfolio(user_id=g.user.id)
        g.db.add(row)
    else:
        _lock(row)
    row.name = name.strip()
    row.spec_json = canonical(
        {
            **selector,
            "spec": cfg.spec,
            "portfolio": options,
            "initial_capital": cfg.initial_capital,
            "commission": cfg.commission,
            "slippage": cfg.slippage,
            "half_spread": cfg.half_spread,
        }
    )
    g.db.commit()
    return jsonify(success=True, portfolio=_view(row))


@saved_bp.route("/portfolios", methods=["GET", "POST"])
@auth_required
@validated
def collection():
    if request.method == "POST":
        return _save(_body())
    rows = (
        g.db.query(Portfolio.id, Portfolio.name)
        .filter_by(user_id=g.user.id, deleted_at=None)
        .order_by(Portfolio.updated_at.desc(), Portfolio.id.desc())
    )
    return jsonify(success=True, portfolios=[{"id": r.id, "name": r.name} for r in rows])


@saved_bp.post("/watchlists/<int:wid>/to-portfolio")
@auth_required
@validated
def convert(wid):
    watch = g.db.query(Watchlist).filter_by(id=wid, user_id=g.user.id).first()
    if not watch:
        return json_error("Watchlist not found", 404)
    data = _body()
    if "watchlist_id" in data or ("symbols" in data and data["symbols"] != watch.symbols()):
        return json_error("Use the selected watchlist symbols")
    if not {"spec", "builtin_id", "strategy_id"} & data.keys():
        data["builtin_id"] = "builtin_ewmac_trend"
    return _save({"name": watch.name, **data, "symbols": watch.symbols()})


@saved_bp.route("/portfolios/<int:pid>", methods=["GET", "PUT", "DELETE"])
@auth_required
@validated
def detail(pid):
    row = _owned(pid)
    if request.method == "PUT":
        return _save(_body(), row)
    if request.method == "DELETE":
        _lock(row)
        if (
            g.db.query(PaperSession.id)
            .filter_by(user_id=g.user.id, portfolio_id=pid)
            .filter(PaperSession.status.in_(("active", "stepping")))
            .first()
        ):
            return json_error("Stop the active portfolio session before deleting", 409)
        row.deleted_at = datetime.now(UTC).replace(tzinfo=None)
        g.db.commit()
        return jsonify(success=True)
    runs = (
        g.db.query(PortfolioRun.id, PortfolioRun.kind)
        .filter_by(user_id=g.user.id, portfolio_id=pid)
        .order_by(PortfolioRun.id.desc())
    )
    return jsonify(success=True, portfolio=_view(row), runs=[{"id": r.id, "kind": r.kind} for r in runs])


def _run(rid, pid=None):
    if type(rid) is not int:
        raise ValueError("Expected a run ID")
    run = g.db.query(PortfolioRun).filter_by(id=rid, user_id=g.user.id).first()
    if not run or (pid is not None and run.portfolio_id != pid):
        raise PortfolioAccessError("Portfolio run not found", 404)
    return run


@saved_bp.get("/portfolios/runs/<int:rid>")
@auth_required
@validated
def archived(rid):
    run = _run(rid)
    return jsonify(
        success=True,
        run_id=rid,
        portfolio_id=run.portfolio_id,
        kind=run.kind,
        inputs=json.loads(run.inputs_json),
        **json.loads(run.result_json),
    )


@saved_bp.post("/portfolios/<int:pid>/checks", defaults={"kind": "checks"})
@saved_bp.post("/portfolios/<int:pid>/backtest", defaults={"kind": "backtest"})
@auth_required
@rate_limited
@limits.bounded
@validated
def execute(pid, kind):
    row = _owned(pid)
    data = _body()
    if set(data) == {"run_id"}:
        inputs = json.loads(_run(data["run_id"], pid).inputs_json)
        panel, config = restore(inputs)
    else:
        if data.keys() - SELECTORS:
            raise ValueError("Use only data selectors or an archived run ID")
        saved = json.loads(row.spec_json)
        config = PortfolioSpec.parse(**saved)
        selector = _selector({**saved, **data})
        panel, _ = portfolio_panel(selector, config)
        inputs = {**freeze(panel, config), "selector": selector, "name": row.name}
    report = research_report(panel, config)
    run = PortfolioRun(
        user_id=g.user.id,
        portfolio_id=pid,
        kind=kind,
        inputs_json=canonical(inputs),
        result_json=canonical(report),
    )
    limits.remaining()
    _lock(row)
    g.db.add(run)
    g.db.commit()
    return jsonify(success=True, run_id=run.id, portfolio_id=pid, kind=kind, **report)


@rate_limited
@limits.bounded
@validated
def start_saved(data):
    row = _owned(data["portfolio_id"])
    if data.keys() - {"portfolio_id", "execution_mode"} or data.get("execution_mode", "paper") != "paper":
        raise ValueError("Saved portfolios support paper only, without overrides")
    saved = json.loads(row.spec_json)
    config = PortfolioSpec.parse(**saved)
    panel, meta = portfolio_panel(saved, config)
    _lock(row)
    return start_panel(config, panel, meta, portfolio_id=row.id)
