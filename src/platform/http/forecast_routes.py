"""Read-only forecast diagnostics; no broker or paper execution."""

from flask import Blueprint, g, jsonify, request

from .. import limits
from ..data.panel import panel_for_request, validate_symbols
from ..db import StrategyRecord, Watchlist
from ..forecast.combine import handcraft_preview
from ..forecast.scaling import scalar_estimate
from ..marketdata.base import MarketDataError
from ..marketdata.service import MarketDataRequest
from ..research.robustness import add_trial, family_hash
from ..sizing import normalize_timeframe, resolve_sizing_timeframe
from ..web import json_error, optional_auth, rate_limited
from .analytics_routes import save_research


forecast_bp = Blueprint("forecast", __name__, url_prefix="/forecast")


@forecast_bp.post("/preview")
@optional_auth
@rate_limited
@limits.bounded
def preview():
    from ..routes import _resolve_spec, simulate_dsl

    data = request.get_json()
    if not isinstance(data, dict):
        return json_error("Expected an object")
    if "strategy_id" in data:
        if not g.user:
            return json_error("Authentication required", 401)
        if type(data["strategy_id"]) is not int or not g.db.query(StrategyRecord).filter_by(
                id=data["strategy_id"], user_id=g.user.id).first():
            return json_error("Strategy not found", 404)
    try:
        spec = _resolve_spec(g.db, data, g.user)
        if "forecast" not in spec:
            return json_error("Choose a forecast strategy")
        result, spec, meta = simulate_dsl(data, spec)
        report = dict(spec=spec, history=result.equity_curve.detail.tolist(), market_data=meta,
                      pending_intent=result.pending_intent, warnings=result.strategy_params["warnings"])
        if g.user:
            limits.remaining()
            add_trial(g.db, g.user.id, family_hash(spec), meta["dataset_id"], "forecast_preview",
                      "total_return_pct", {"params":{"spec":spec}, "objective_value":result.total_return_pct},
                      exposed=not meta["development_only"])
            report["run_id"] = save_research("forecast_preview", spec, data, report)
        return jsonify(success=True, **report)
    except (ValueError, KeyError, TypeError, OverflowError, MarketDataError) as exc:
        return json_error(exc)


@forecast_bp.post("/handcraft")
@optional_auth
@rate_limited
@limits.bounded
def weights_preview():
    data = request.get_json()
    fields = {"correlations", "groups", "sharpes", "years", "known_cost", "forecasts", "account"}
    if not isinstance(data, dict) or "correlations" not in data or data.keys() - fields:
        return json_error("Provide correlations and optional handcraft scenario settings")
    try:
        result = handcraft_preview(data["correlations"], **{k: v for k,v in data.items() if k != "correlations"})
        if g.user:
            limits.remaining()
            result["run_id"] = save_research("handcraft", data, data, result)
        return jsonify(success=True, **result)
    except (ValueError, TypeError, ArithmeticError) as exc:
        return json_error(exc)


def daily_panel(data, symbols, n_rules):
    names = validate_symbols(symbols)
    req = MarketDataRequest.from_mapping({"lookback": 500, **data})
    if normalize_timeframe(req.timeframe) != "1d":
        raise ValueError("Forecast calibration requires daily bars")
    limits.check_work(len(names), req.lookback, n_rules)
    panel = panel_for_request(names, req)
    for name, meta in panel.meta.items():
        if "error" in meta:
            error = limits.ProviderUnavailable if meta["status"] == 503 else limits.InsufficientData
            raise error(f"{name}: {meta['error']}")
        if resolve_sizing_timeframe(meta=meta, request_timeframe=data.get("timeframe")) != "1d":
            raise ValueError("Forecast calibration requires daily bars")
    if panel.index.normalize().has_duplicates:
        raise ValueError("Expected one aligned daily observation per session")
    return panel


@forecast_bp.post("/scalar-estimate")
@optional_auth
@rate_limited
@limits.bounded
def estimate():
    data = request.get_json()
    if not isinstance(data, dict):
        return json_error("Expected a JSON object")
    symbols = data.get("symbols", [data.get("symbol", "RELIANCE")])
    if "watchlist_id" in data:
        if not g.user:
            return json_error("Authentication required", 401)
        if type(data["watchlist_id"]) is not int or "symbols" in data:
            return json_error("Provide either watchlist_id or symbols")
        watchlist = g.db.query(Watchlist).filter_by(user_id=g.user.id, id=data["watchlist_id"]).first()
        if not watchlist:
            return json_error("Watchlist not found", 404)
        symbols = watchlist.symbols()
    rules = data.get("rules")
    if not isinstance(rules, list) or not rules:
        return json_error("Expected a nonempty rules array")
    try:
        limits.bounded_int(len(rules), "rules", limits.MAX_GRID)
        panel = daily_panel(data, symbols, len(rules))
        result = scalar_estimate(panel, rules, data.get("vol_span", 36))
        if g.user:
            limits.remaining()
            result["run_id"] = save_research("scalar_estimate", {"rules": rules}, data, result)
        return jsonify(success=True, **result)
    except (ValueError, KeyError, TypeError, OverflowError, MarketDataError) as exc:
        return json_error(exc)
