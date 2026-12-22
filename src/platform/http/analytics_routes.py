"""Owner-scoped, read-only simulations and saved research reports."""

from datetime import date
import hashlib
import json
import math

from flask import Blueprint, g, jsonify, request
import pandas as pd

from .. import limits
from ..analytics.tearsheet import build_tearsheet
from ..db import PaperSession, ResearchRun, StrategyRecord
from ..marketdata.base import MarketDataError
from ..marketdata.service import MarketDataRequest, load_market_frame
from ..web import auth_required, json_error, json_safe, optional_auth, rate_limited


analytics_bp = Blueprint("analytics", __name__, url_prefix="/analytics")


def save_research(kind, spec, params, result):
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":"), allow_nan=False)
    run = ResearchRun(user_id=g.user.id, kind=kind, spec_hash=hashlib.sha256(canonical.encode()).hexdigest(),
                      params_json=json.dumps(json_safe(params), allow_nan=False),
                      result_json=json.dumps(json_safe(result), allow_nan=False))
    g.db.add(run)
    g.db.commit()
    return run.id


@analytics_bp.get("/runs/<int:run_id>")
@auth_required
def get_run(run_id):
    run = g.db.query(ResearchRun).filter_by(id=run_id, user_id=g.user.id).first()
    if not run:
        return json_error("Research run not found", 404)
    return jsonify(success=True, kind=run.kind, run_id=run.id, spec_hash=run.spec_hash,
                   params=json.loads(run.params_json), result=json.loads(run.result_json))


def _benchmark(frame):
    try:
        req = MarketDataRequest.from_mapping({
            "provider": "yahoo", "source": "live", "symbol": "NIFTY 50", "timeframe": "1d",
            "start": str(pd.Timestamp(frame.date.iloc[0]).date()),
            "end": str(pd.Timestamp(frame.date.iloc[-1]).date()),
            "lookback": min(limits.MAX_PANEL_BARS, len(frame)),
        })
        prices, _ = load_market_frame(req)
        return prices.assign(close=prices.close.where(prices.tradable))
    except (MarketDataError, limits.InsufficientData, limits.ProviderUnavailable, ValueError):
        return None


@analytics_bp.post("/tearsheet")
@optional_auth
@rate_limited
@limits.bounded
def tearsheet():
    from ..routes import _resolve_spec, simulate_dsl

    data = request.json
    if not isinstance(data, dict):
        return json_error("Expected a JSON object")
    if data.get("benchmark") not in (None, "NIFTY 50"):
        return json_error("Optional benchmark must be NIFTY 50")
    try:
        options = {"financing": data.get("financing", "funded")}
        for key in ("annual_rate", "daily_icv"):
            if key in data:
                number = float(data[key])
                if not math.isfinite(number) or (key == "daily_icv" and number <= 0):
                    raise ValueError(f"Invalid {key}")
                options[key] = number
        if "rate_as_of" in data:
            options["rate_as_of"] = date.fromisoformat(data["rate_as_of"]).isoformat()
        if "paper_session_id" in data:
            if not g.user:
                return json_error("Authentication required", 401)
            session = g.db.query(PaperSession).filter_by(
                id=int(data["paper_session_id"]), user_id=g.user.id).first()
            if not session:
                return json_error("Paper session not found", 404)
            meta = session.meta()
            if meta.get("execution_mode") != "paper":
                return json_error("Only simulated paper sessions are supported")
            history = json.loads(session.equity_json)
            if not history or history[0].get("bar_index") != 0:
                return json_error("Complete paper history is required", 422)
            frame = pd.DataFrame(history)
            spec = json.loads(session.spec_json)
            initial, fills = session.initial_capital, json.loads(session.fills_json)
        else:
            if "strategy_id" in data:
                if not g.user:
                    return json_error("Authentication required", 401)
                owned = g.db.query(StrategyRecord).filter_by(
                    id=int(data["strategy_id"]), user_id=g.user.id).first()
                if not owned:
                    return json_error("Strategy not found", 404)
            spec = _resolve_spec(g.db, data, g.user)
            if g.user:
                from ..research.robustness import lock_dataset
                from ..routes import _load_frame_for_request
                full, _ = _load_frame_for_request(data, spec=spec)
                lock_dataset(g.db, g.user.id, spec, full)
            result, spec, meta = simulate_dsl(data, spec)
            frame, initial, fills = result.equity_curve, result.initial_capital, result.fills
            meta.update(fill=result.strategy_params["fill"], execution_warnings=result.strategy_params["warnings"],
                        cost_schedule=result.strategy_params.get("cost_schedule"))
        benchmark = _benchmark(frame) if data.get("benchmark") else None
        report = build_tearsheet(frame, initial_capital=initial, fills=fills, meta=meta,
                                 benchmark=benchmark, **options)
        if data.get("benchmark") and not report["benchmark"]:
            report["warnings"].append("NIFTY 50 benchmark unavailable or insufficient aligned returns.")
    except (ValueError, TypeError, KeyError, OverflowError, MarketDataError) as exc:
        return json_error(exc)
    run_id = None
    if g.user:
        params = {**options, "spec": spec, "paper_session_id": data.get("paper_session_id"),
                  "benchmark": data.get("benchmark"), "initial_capital": initial,
                  "market_data": {k: meta.get(k) for k in ("symbol", "resolved_provider", "coverage",
                                                           "basis", "as_of", "fill", "cost_schedule")}}
        limits.remaining()
        run_id = save_research("tearsheet", spec, params, report)
    return jsonify(success=True, run_id=run_id, tearsheet=report)
