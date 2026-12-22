"""Owner-scoped portfolio research. Weights are a preview, never a trading instruction."""

import json

from flask import Blueprint, g, jsonify, request

from .. import limits
from ..data.panel import load_panel
from ..db import ResearchHoldout, StrategyRecord, Watchlist
from ..dsl import validate_spec
from ..marketdata.base import MarketDataError
from ..portfolio.weights import check_portfolio_work, fit_schedule, subsystem_returns
from ..research.robustness import development, snapshot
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
