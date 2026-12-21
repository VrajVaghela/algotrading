"""Owner-scoped portfolio research. Weights are a preview, never a trading instruction."""

from flask import Blueprint, g, jsonify, request

from .. import limits
from ..db import StrategyRecord, Watchlist
from ..dsl import validate_spec
from ..marketdata.base import MarketDataError
from ..portfolio.weights import check_portfolio_work, fit_schedule, subsystem_returns
from ..web import json_error, optional_auth, rate_limited
from .analytics_routes import save_research
from .forecast_routes import daily_panel

portfolio_bp = Blueprint("portfolios", __name__, url_prefix="/portfolios")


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
        panel = daily_panel(data, symbols, len(rules) ** 2)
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
