"""Flask blueprints for platform APIs."""

from __future__ import annotations

import json
import math
from typing import Optional

from flask import Blueprint, g, jsonify, request
from sqlalchemy.orm import Session

from .auth import authenticate, create_token, get_bearer_user, register_user, user_to_dict
from .analytics.tearsheet import summary
from .http.analytics_routes import analytics_bp
from .http.forecast_routes import forecast_bp
from .http.portfolio_routes import (portfolio_bp, portfolio_requested, portfolio_backtest,
                                    start_portfolio, portfolio_panel)
from .http.saved_portfolio_routes import saved_bp, start_saved
from .portfolio.spec import PortfolioSpec
from .http.research_routes import research_bp
from .http.risk_routes import risk_bp
from .http.ops_routes import ops_bp
from .http.journal_routes import journal_bp
from .journal import checklists
from .ops import audit
from .portfolio_risk.policies import record as record_risk_events
from .research.robustness import add_trial, development, family_hash, trial_summary
from .compare import compare_strategies
from .data.panel import panel_for_request, validate_symbols
from .db import (
    BacktestRun,
    PaperSession,
    StorageUnavailable,
    StrategyLike,
    StrategyRecord,
    Watchlist,
    init_db,
    require_session_storage,
)
from .dsl import DSLValidationError, humanize_spec, spec_to_python_stub, validate_spec
from .dsl_strategy import DSLStrategy
from .library import builtin_strategies, filter_library, get_builtin
from . import limits
from .web import auth_required, json_error, json_safe, optional_auth, rate_limited, with_db
from .nl import MAX_NL_CHARS, compile_natural_language
from .broker.base import BrokerError, sanitize_broker_message
from .broker.factory import (
    choose_broker,
    credentials_present,
    live_enabled,
    require_live_allowed,
    user_authorized_for_live,
)
from .broker.service import broker_status
from .marketdata.base import MarketDataError
from .marketdata.service import MarketDataRequest, load_market_frame, provider_status
from .optimize import run_grid_search, walk_forward
from .paper import (
    StepLeaseLost,
    claim_session_for_step,
    commit_owned_session,
    reconcile_stopped_session,
    release_session_step,
    require_live_sizing,
    require_live_market,
    session_to_dict,
    start_paper_session,
    step_paper_session,
    stop_paper_session,
)
from .costs import estimate_costs
from .data.quality import last_tradable_row
from .risk import RiskConfig, merge_risk_into_spec
from .sanitize import sanitize_text
from .sizing import cadence_requires_timeframe, daily_instrument_vol_series, preview_sizing, resolve_sizing_timeframe

MAX_PAPER_BARS_PER_STEP = 100
MAX_LIBRARY_PUBLIC = 50

platform_bp = Blueprint("platform", __name__, url_prefix="/api")
platform_bp.register_blueprint(analytics_bp)
platform_bp.register_blueprint(forecast_bp)
platform_bp.register_blueprint(portfolio_bp)
platform_bp.register_blueprint(saved_bp)
platform_bp.register_blueprint(research_bp)
platform_bp.register_blueprint(risk_bp)
platform_bp.register_blueprint(ops_bp)
platform_bp.register_blueprint(journal_bp)


@platform_bp.errorhandler(StorageUnavailable)
def storage_unavailable(error):
    return jsonify(success=False, error=str(error)), 503


for _error in (limits.LimitExceeded, limits.InsufficientData, limits.ProviderUnavailable):
    platform_bp.app_errorhandler(_error)(json_error)


_db_ready = False


def ensure_db() -> None:
    """Create tables lazily so import/build does not require a live DB."""
    global _db_ready
    if _db_ready:
        return
    init_db()
    _db_ready = True


@platform_bp.before_app_request
def _ensure_db_before_request():
    ensure_db()


@platform_bp.route("/auth/register", methods=["POST"])
@with_db
def api_register():
    from .rate_limit import AUTH_LIMITER, client_key

    if not AUTH_LIMITER.allow(f"register:{client_key()}"):
        return jsonify({"success": False, "error": "Too many attempts; try again shortly."}), 429
    data = request.json or {}
    try:
        user = register_user(
            g.db,
            email=data.get("email", ""),
            password=data.get("password", ""),
            display_name=data.get("display_name"),
        )
        token = create_token(user)
        return jsonify({"success": True, "token": token, "user": user_to_dict(user)})
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"success": False, "error": f"Registration failed: {e}"}), 500


@platform_bp.route("/auth/login", methods=["POST"])
@with_db
def api_login():
    from .rate_limit import AUTH_LIMITER, client_key

    if not AUTH_LIMITER.allow(f"login:{client_key()}"):
        return jsonify({"success": False, "error": "Too many attempts; try again shortly."}), 429
    data = request.json or {}
    try:
        user = authenticate(g.db, data.get("email", ""), data.get("password", ""))
        token = create_token(user)
        return jsonify({"success": True, "token": token, "user": user_to_dict(user)})
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 401
    except Exception as e:
        return jsonify({"success": False, "error": f"Login failed: {e}"}), 500


@platform_bp.route("/auth/me", methods=["GET"])
@auth_required
def api_me():
    return jsonify({"success": True, "user": user_to_dict(g.user)})


@platform_bp.route("/library", methods=["GET"])
@optional_auth
def api_library():
    tag = request.args.get("tag")
    q = request.args.get("q")
    builtins = filter_library(builtin_strategies(), tag=tag, q=q)
    # Attach like counts for builtins
    for b in builtins:
        likes = g.db.query(StrategyLike).filter_by(target_key=b["id"]).count()
        b["likes"] = likes

    public_user = []
    rows = (
        g.db.query(StrategyRecord)
        .filter(StrategyRecord.is_public.is_(True))
        .order_by(StrategyRecord.likes_count.desc(), StrategyRecord.updated_at.desc())
        .limit(MAX_LIBRARY_PUBLIC)
        .all()
    )
    for r in rows:
        tags = json.loads(r.tags_json or "[]") or ["community"]
        item = {
            "id": f"user_{r.id}",
            "db_id": r.id,
            "name": sanitize_text(r.name, 120),
            "description": sanitize_text(r.description, 1000),
            "tags": tags,
            "source": "user",
            "is_public": True,
            "spec": r.spec(),
            "natural_language": sanitize_text(r.natural_language, MAX_NL_CHARS),
            "likes": r.likes_count or 0,
            "forked_from": r.forked_from,
        }
        public_user.append(item)
    public_user = filter_library(public_user, tag=tag, q=q)

    mine = []
    if g.user:
        for r in (
            g.db.query(StrategyRecord)
            .filter_by(user_id=g.user.id)
            .order_by(StrategyRecord.updated_at.desc())
            .limit(100)
            .all()
        ):
            tags = json.loads(r.tags_json or "[]") or ["mine"]
            mine.append(
                {
                    "id": f"user_{r.id}",
                    "db_id": r.id,
                    "name": sanitize_text(r.name, 120),
                    "description": sanitize_text(r.description, 1000),
                    "tags": tags,
                    "source": r.source,
                    "is_public": r.is_public,
                    "spec": r.spec(),
                    "natural_language": sanitize_text(r.natural_language, MAX_NL_CHARS),
                    "likes": r.likes_count or 0,
                    "forked_from": r.forked_from,
                }
            )
        mine = filter_library(mine, tag=tag, q=q)
    return jsonify({"success": True, "builtin": builtins, "community": public_user, "mine": mine})


@platform_bp.route("/strategies/compile-nl", methods=["POST"])
@optional_auth
def api_compile_nl():
    data = request.json or {}
    text = data.get("text") or data.get("natural_language") or ""
    want_llm = bool(data.get("use_llm", False))
    # LLM calls spend provider credits — require a signed-in user.
    if want_llm and not g.user:
        return jsonify({
            "success": False,
            "error": "Sign in required to use LLM refinement. Rule-based compile works without it.",
        }), 401
    use_llm = want_llm and bool(g.user)
    try:
        result = compile_natural_language(text, use_llm=use_llm)
        if data.get("include_python_stub"):
            result["python_stub"] = spec_to_python_stub(result["spec"])
        return jsonify({"success": True, **result})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 400


@platform_bp.route("/strategies/validate", methods=["POST"])
@with_db
def api_validate_spec():
    data = request.json or {}
    try:
        spec = validate_spec(data.get("spec") or data)
        return jsonify({"success": True, "spec": spec, "explanation": humanize_spec(spec)})
    except DSLValidationError as e:
        return jsonify({"success": False, "errors": e.errors}), 400


@platform_bp.route("/strategies", methods=["POST"])
@auth_required
def api_save_strategy():
    data = request.json or {}
    try:
        spec = validate_spec(data.get("spec") or {})
    except DSLValidationError as e:
        return jsonify({"success": False, "errors": e.errors}), 400

    tags = data.get("tags") or []
    rec = StrategyRecord(
        user_id=g.user.id,
        name=sanitize_text(data.get("name") or spec.get("name") or "Untitled", 120),
        description=sanitize_text(data.get("description") or humanize_spec(spec), 1000),
        source=sanitize_text(data.get("source") or "dsl", 32),
        spec_json=json.dumps(spec),
        natural_language=sanitize_text(data.get("natural_language"), MAX_NL_CHARS) or None,
        is_public=bool(data.get("is_public", False)),
        tags_json=json.dumps(tags),
        forked_from=data.get("forked_from"),
    )
    g.db.add(rec)
    g.db.commit()
    g.db.refresh(rec)
    return jsonify(
        {
            "success": True,
            "strategy": {
                "id": rec.id,
                "name": rec.name,
                "description": rec.description,
                "spec": spec,
                "is_public": rec.is_public,
                "natural_language": rec.natural_language,
            },
        }
    )


@platform_bp.route("/strategies/<int:strategy_id>", methods=["GET"])
@auth_required
def api_get_strategy(strategy_id: int):
    rec = g.db.query(StrategyRecord).filter_by(id=strategy_id, user_id=g.user.id).first()
    if not rec:
        # allow reading public
        rec = g.db.query(StrategyRecord).filter_by(id=strategy_id, is_public=True).first()
    if not rec:
        return jsonify({"success": False, "error": "Not found"}), 404
    return jsonify(
        {
            "success": True,
            "strategy": {
                "id": rec.id,
                "name": rec.name,
                "description": rec.description,
                "spec": rec.spec(),
                "is_public": rec.is_public,
                "natural_language": rec.natural_language,
                "source": rec.source,
            },
        }
    )


def _resolve_spec(db: Session, data: dict, user=None) -> dict:
    if data.get("spec"):
        return validate_spec(data["spec"])
    if data.get("builtin_id"):
        return get_builtin(data["builtin_id"])["spec"]
    if data.get("strategy_id") and user:
        rec = db.query(StrategyRecord).filter_by(id=int(data["strategy_id"])).first()
        if not rec:
            raise ValueError("strategy_id not found")
        if rec.user_id != user.id and not rec.is_public:
            raise ValueError("strategy not accessible")
        return rec.spec()
    raise ValueError("Provide spec, builtin_id, or strategy_id")


def _load_frame_for_request(data: dict, spec: Optional[dict] = None, *, audit=False):
    req = MarketDataRequest.from_mapping(data, spec=spec)
    df, meta = load_market_frame(req)
    if not audit and "flags" in df and any("invalid_ohlc" in flags for flags in df["flags"]):
        raise MarketDataError("Invalid OHLC; inspect /api/marketdata/ohlcv before using this series.")
    meta = dict(meta or {})
    # Only a timeframe the caller actually sent is a CSV request field.
    # MarketDataRequest defaults to Spec/1d and must not count as provenance.
    raw_tf = data.get("timeframe")
    if raw_tf:
        meta["explicit_timeframe"] = str(raw_tf).strip().lower()
    return df, meta


def _csv_dataset_meta():
    from ..api_server import get_dataset_timeframe

    return {"resolved_source": "csv", "dataset_timeframe": get_dataset_timeframe()}


def _research_frame(data, specs):
    from ..api_server import get_data

    forecasts = [spec for spec in specs if "forecast" in spec]
    if not forecasts:
        return get_data(), _csv_dataset_meta()
    if len({s["universe"]["symbols"][0] for s in forecasts}) > 1:
        raise ValueError("Compare forecasts on a single instrument")
    return _load_frame_for_request(data, forecasts[0])


def _frame_for_session(session: PaperSession):
    meta = session.meta() if hasattr(session, "meta") else json.loads(session.meta_json or "{}")
    if "portfolio_config" in meta and meta.get("execution_mode") == "paper":
        return portfolio_panel(meta["portfolio_request"], PortfolioSpec(**meta["portfolio_config"]))
    req = MarketDataRequest(
        source=meta.get("resolved_source") or meta.get("source") or "csv",
        provider=meta.get("resolved_provider") or meta.get("provider"),
        symbol=meta.get("symbol"),
        timeframe=meta.get("timeframe") or "1d",
        lookback=int(meta.get("lookback") or 180),
        start=meta.get("start"),
        end=meta.get("end"),
        adjusted=meta.get("adjusted") is True,
        full_csv=meta.get("full_csv", True),
    )
    frame, fresh = load_market_frame(req)
    if "flags" in frame and any("invalid_ohlc" in flags for flags in frame["flags"]):
        raise MarketDataError("Invalid OHLC; session cannot advance.")
    return frame, fresh


@platform_bp.route("/marketdata/providers", methods=["GET"])
def api_marketdata_providers():
    return jsonify({"success": True, **provider_status()})


def _requested_panel(symbols, data, *, spec=None, replay=False):
    req = MarketDataRequest.from_mapping({"lookback": 500, **data}, spec=spec)
    return panel_for_request(symbols, req, watchlist_replay=replay)


@platform_bp.route("/marketdata/panel", methods=["POST"])
@optional_auth
@rate_limited
@limits.bounded
def api_marketdata_panel():
    data = request.json
    if not isinstance(data, dict) or ("symbols" in data) == ("watchlist_id" in data):
        return json_error("Supply either symbols or watchlist_id.")
    symbols = data.get("symbols")
    if "watchlist_id" in data:
        if not g.user:
            return json_error("Authentication required", 401)
        if type(data["watchlist_id"]) is not int:
            return json_error("watchlist_id must be an integer.")
        watchlist = g.db.query(Watchlist).filter_by(id=data["watchlist_id"], user_id=g.user.id).first()
        if not watchlist:
            return json_error("Watchlist not found", 404)
        symbols = watchlist.symbols()
    try:
        panel = _requested_panel(symbols, data)
    except (ValueError, MarketDataError) as exc:
        return json_error(exc)
    return jsonify(success=True, symbols=panel.symbols, index=panel.index.map(lambda t: t.isoformat()).tolist(),
                   close=panel.close.to_dict("list"), available=panel.available.to_dict("list"),
                   tradable=panel.tradable.to_dict("list"), meta=panel.meta, shared_series=False)


@platform_bp.route("/broker/status", methods=["GET"])
@with_db
def api_broker_status():
    """Paper/live readiness and broker credential presence (no secret values).

    Public status is passive. Active broker probes require auth and broker-account
    authorization so an unauthenticated caller cannot trigger login or see upstream errors.
    """
    from .auth import get_bearer_user

    g.user = get_bearer_user(g.db)
    want_probe = str(request.args.get("probe") or "").lower() in ("1", "true", "yes")
    if want_probe:
        if not g.user:
            return jsonify({"success": False, "error": "Authentication required for broker probe"}), 401
        if not user_authorized_for_live(g.user):
            return jsonify({"success": False, "error": "Broker-account authorization required for probe"}), 403
    try:
        payload = broker_status(probe=want_probe)
        try:
            require_session_storage(g.db, live=True)
            payload["durable_storage"] = True
        except StorageUnavailable:
            payload["durable_storage"] = False
    except BrokerError as e:
        return jsonify({"success": False, "error": sanitize_broker_message(str(e))}), 400
    return jsonify({"success": True, **payload})


@platform_bp.route("/marketdata/ohlcv", methods=["GET", "POST"])
@rate_limited
@limits.bounded
def api_marketdata_ohlcv():
    data = request.json if request.method == "POST" else (request.args.to_dict() or {})
    if not isinstance(data, dict):
        return json_error("Expected a JSON object")
    try:
        limit = limits.bounded_int(data.get("limit", 500), "limit", limits.MAX_PANEL_BARS)
        df, meta = _load_frame_for_request(data, audit=True)
    except (MarketDataError, ValueError) as e:
        return jsonify({"success": False, "error": str(e)}), 400
    rows = df.tail(limit).copy()
    meta["response_truncated"] = len(rows) < len(df)
    rows["date"] = rows["date"].map(lambda ts: ts.isoformat())
    return jsonify(
        {
            "success": True,
            "meta": meta,
            "bars": rows.to_dict(orient="records"),
            "count": len(df),
        }
    )


def _development_frame(df, market_meta, spec=None):
    full_size = len(df)
    df, dataset = development(g.db, g.user, df, [spec] if spec else [])
    if dataset:
        market_meta.update(dataset_id=dataset, development_only=len(df) < full_size)
    if len(df) < full_size:
        end = df.date.iat[-1].isoformat()
        market_meta.update(bars=len(df), as_of=end, end=end,
                           actions=[a for a in market_meta["actions"] if a["date"] <= end],
                           warnings=["Locked holdout excluded; development history only."],
                           coverage=dict(start=df.date.iat[0].isoformat(), end=end, actual=len(df),
                                         sessions=df.date.dt.normalize().nunique(),
                                         quarantined=int((~df.tradable).sum())))
    return df


def simulate_dsl(data, spec):
    """Resolve the same inputs and costs for both Studio and research reports."""
    from ..backtest_engine import run_backtest
    from ..data_loader import DataLoader

    df, market_meta = _load_frame_for_request(data, spec=spec)
    if data.get("risk"):
        spec = validate_spec(merge_risk_into_spec(spec, data["risk"]))
    df = _development_frame(df, market_meta, spec)
    timeframe = DataLoader().detect_timeframe(df)
    strategy = DSLStrategy(spec=spec, data_timeframe=timeframe)
    initial_capital = float(data.get("initial_capital", 100000))
    commission = float(data.get("commission", 0.001))
    slippage = float(data.get("slippage", 0.0005))
    risk = RiskConfig.from_spec(spec)
    risk.bind_frame_cadence(df, meta=market_meta, spec=spec, request_timeframe=data.get("timeframe"))
    if data.get("half_spread") is not None:
        risk.half_spread = float(data.get("half_spread") or 0.0)
    if not math.isfinite(initial_capital) or initial_capital <= 0:
        raise ValueError("Expected positive initial capital")
    if not (0 <= commission < 1 and 0 <= slippage < 1 and 0 <= risk.half_spread < 1 - slippage):
        raise ValueError("Invalid commission, slippage or spread")
    result = run_backtest(df, strategy, initial_capital=initial_capital, commission=commission,
                          slippage=slippage, half_spread=risk.half_spread, risk=risk)
    return result, strategy.spec, market_meta


@platform_bp.route("/backtest/dsl", methods=["POST"])
@optional_auth
@rate_limited
@limits.bounded
def api_backtest_dsl():
    """Run backtest for a DSL Spec using shared engine."""
    from ..api_server import serialize_backtest_result
    from ..performance import calculate_metrics

    data = request.json or {}
    try:
        spec = _resolve_spec(g.db, data, g.user)
        if portfolio_requested(data, spec):
            return portfolio_backtest(data, spec)
        result, spec, market_meta = simulate_dsl(data, spec)
    except DSLValidationError as e:
        return jsonify(success=False, error=str(e), errors=e.errors), 400
    except (ValueError, TypeError, KeyError, MarketDataError) as e:
        return json_error(e)
    metrics = calculate_metrics(result)
    payload = serialize_backtest_result(result, metrics, result.initial_capital)
    if "forecast" in spec:
        payload["forecast_history"] = result.equity_curve.detail.tolist()
    try:
        payload["analytics_v2"] = summary(result.equity_curve, result.initial_capital, fills=result.fills)
    except ValueError as e:
        payload["analytics_v2"] = {"warning": str(e)}

    if g.user:
        run = BacktestRun(
            user_id=g.user.id,
            strategy_id=data.get("strategy_id"),
            strategy_name=result.strategy_name,
            params_json=json.dumps({"spec": spec, "market_data": market_meta,
                                    "cost_schedule": result.strategy_params.get("cost_schedule"),
                                    "fill": payload["fill"], "warnings": payload["warnings"]}),
            metrics_json=json.dumps(payload.get("metrics") or {}),
            summary_json=json.dumps(payload.get("summary") or {}),
        )
        family = family_hash(spec)
        add_trial(g.db, g.user.id, family, market_meta["dataset_id"], "backtest", "total_return_pct",
                  {"params": {"spec": spec}, "objective_value": result.total_return_pct},
                  exposed=not market_meta["development_only"])
        g.db.add(run)
        g.db.commit()
        payload["research"] = trial_summary(g.db, g.user.id, family)
        payload["run_id"] = run.id

    payload["spec"] = spec
    payload["explanation"] = humanize_spec(spec)
    payload["market_data"] = market_meta
    return jsonify(payload)


@platform_bp.route("/paper/start", methods=["POST"])
@auth_required
def api_paper_start():
    data = request.json or {}
    execution_mode = str(data.get("execution_mode") or "paper").strip().lower()
    broker_req = data.get("broker") or data.get("broker_provider")
    try:
        require_live_allowed(
            execution_mode=execution_mode,
            confirm_live=data.get("confirm_live"),
            user=g.user,
        )
        if "portfolio_id" in data:
            return start_saved(data)
        spec = _resolve_spec(g.db, data, g.user)
        if portfolio_requested(data, spec):
            return start_portfolio(data, spec)
        if data.get("risk"):
            spec = validate_spec(merge_risk_into_spec(spec, data["risk"]))
        if execution_mode == "live":
            require_live_sizing(spec, data)
            if data.get("strategy_id"):
                owned = g.db.query(StrategyRecord).filter_by(
                    id=int(data["strategy_id"]), user_id=g.user.id
                ).first()
                if not owned:
                    return jsonify(success=False, error="Strategy not found"), 404
            resolved_broker = choose_broker(broker_req)
            if not credentials_present(resolved_broker):
                raise BrokerError("Selected broker credentials unavailable.")
            require_session_storage(g.db, live=True)
            if data.get("adjusted", False) is not False:
                raise ValueError("Live execution requires unadjusted market prices.")
            data = {**data, "adjusted": False}
        df, market_meta = _load_frame_for_request(data, spec=spec)
        if execution_mode == "live":
            require_live_market(market_meta or {})
    except (TypeError, ValueError, DSLValidationError, KeyError, MarketDataError, BrokerError) as e:
        return jsonify({"success": False, "error": sanitize_broker_message(str(e))}), getattr(e, "status", 400)

    market_meta = dict(market_meta or {})
    market_meta["execution_mode"] = "live" if execution_mode == "live" else "paper"
    if execution_mode == "live":
        market_meta["broker"] = resolved_broker
        market_meta["resolved_broker"] = resolved_broker
        market_meta["broker_product"] = str(data.get("broker_product") or "CNC").upper()
        market_meta["confirm_live"] = True
        market_meta["authorized_user_id"] = g.user.id
        market_meta["account_key"] = audit.account_key(resolved_broker)
    else:
        market_meta["broker"] = None
        market_meta["resolved_broker"] = None
        broker_name, key = checklists.bind_account(g.user.id, broker_req)
        market_meta.update(evidence_account=key, evidence_broker=broker_name)

    try:
        readiness = None
        if execution_mode == "live":
            market_meta["half_spread"] = float(data["half_spread"] if data.get("half_spread") is not None
                                               else RiskConfig.from_spec(spec).half_spread or 0)
            candidate = PaperSession(user_id=g.user.id, spec_json=json.dumps(DSLStrategy(spec=spec).spec),
                                     slippage=float(data.get("slippage", .0005)),
                                     meta_json=json.dumps(json_safe(market_meta)),
                                     initial_capital=float(data.get("initial_capital", 100000)),
                                     commission=float(data.get("commission", .001)))
            readiness = checklists.evaluate(g.db, g.user, candidate)
            if checklists.strict() and not readiness["ready"]:
                return jsonify(success=False, error="Readiness gaps: " + ", ".join(readiness["gaps"]),
                               readiness=readiness), 400
        session = start_paper_session(
            g.db,
            user_id=g.user.id,
            df=df,
            spec=spec,
            strategy_id=data.get("strategy_id"),
            initial_capital=float(data.get("initial_capital", 100000)),
            commission=float(data.get("commission", 0.001)),
            slippage=float(data.get("slippage", 0.0005)),
            half_spread=float(data["half_spread"]) if data.get("half_spread") is not None else None,
            market_meta=market_meta,
        )
    except (ValueError, TypeError, BrokerError) as e:
        return jsonify({"success": False, "error": sanitize_broker_message(str(e))}), 400
    return jsonify(success=True, session=session_to_dict(session, total_bars=len(df)),
                   readiness=readiness, warnings=readiness["gaps"] if readiness else [])


@platform_bp.route("/paper/<int:session_id>/step", methods=["POST"])
@auth_required
def api_paper_step(session_id: int):
    session = (
        g.db.query(PaperSession)
        .filter_by(id=session_id, user_id=g.user.id)
        .first()
    )
    if not session:
        return jsonify({"success": False, "error": "Session not found"}), 404
    data = request.json or {}
    bars = max(1, min(int(data.get("bars", 1)), MAX_PAPER_BARS_PER_STEP))
    meta = session.meta() if hasattr(session, "meta") else {}
    if meta.get("execution_session") == "intraday_open_close" and any(
        data.get(k) for k in ("schedule", "scheduled", "cron", "auto_run")
    ):
        return json_error("MIS simulations support manual replay only")
    live_exec = str(meta.get("execution_mode") or "paper").lower() == "live"
    if session.status == "stopped" and meta.get("pending_order"):
        return _stopped_response(session, reconcile_stopped_session)
    if live_exec and not meta.get("pending_order"):
        try:
            live_spec = json.loads(session.spec_json)
            require_live_sizing(live_spec, meta)
            if live_spec.get("execution", {}).get("fill") == "next_open" or "forecast" in live_spec:
                return json_error("Use daily plan tickets for live execution")
            require_live_allowed(
                execution_mode="live",
                confirm_live=meta.get("confirm_live"),
                user=g.user,
            )
        except (ValueError, BrokerError) as e:
            if not live_enabled():
                record_risk_events(g.db,session,[{"kind":"kill_switch","reason":"live_disabled"}])
                g.db.commit()
            return jsonify({"success": False, "error": sanitize_broker_message(str(e))}), 400

    claimed = claim_session_for_step(g.db, session_id, g.user.id)
    if claimed is None:
        current = (
            g.db.query(PaperSession)
            .filter_by(id=session_id, user_id=g.user.id)
            .first()
        )
        if current and current.status == "stepping":
            return jsonify({"success": False, "error": "Session step already in progress"}), 409
        return jsonify({"success": False, "error": "Session is not active"}), 400
    session = claimed
    lease = getattr(session, "step_lease", None)
    try:
        require_session_storage(g.db, live=live_exec)
        # A request that observed a pending intent must never turn into a new
        # trade if another worker finished settlement before we got the lease.
        if meta.get("pending_order") or session.meta().get("pending_order"):
            payload = step_paper_session(g.db, session, None, lease=lease)
            return jsonify(success=True, session=payload)
        df, market_meta = _frame_for_session(session)
        merged = {**(session.meta() if hasattr(session, "meta") else {}), **market_meta}
        if live_exec:
            require_live_market(market_meta)
        commit_owned_session(g.db, session, lease, {"meta_json": json.dumps(merged), "status": "stepping"})
        live_feed = market_meta.get("resolved_source") == "live"
        payload = step_paper_session(
            g.db,
            session,
            df,
            bars=1 if live_exec else bars,
            exhaust_completes=not live_feed,
            lease=lease,
        )
        return jsonify({"success": True, "session": payload})
    except StepLeaseLost:
        # Lost the lease: do not release or otherwise write the new owner's row.
        return jsonify({"success": False, "error": "Session step already in progress"}), 409
    except (ValueError, MarketDataError, BrokerError) as e:
        release_session_step(g.db, session, lease)
        return jsonify({"success": False, "error": sanitize_broker_message(str(e))}), 400
    except Exception:
        release_session_step(g.db, session, lease)
        raise


@platform_bp.route("/paper/<int:session_id>", methods=["GET"])
@auth_required
def api_paper_status(session_id: int):
    session = (
        g.db.query(PaperSession)
        .filter_by(id=session_id, user_id=g.user.id)
        .first()
    )
    if not session:
        return jsonify({"success": False, "error": "Session not found"}), 404
    if session.status == "stopped" or session.meta().get("pending_order"):
        return jsonify(success=True, session=session_to_dict(session, total_bars=session.meta().get("bars")))
    try:
        df, _meta = _frame_for_session(session)
        total = len(df.index)
    except (MarketDataError, limits.ProviderUnavailable, limits.InsufficientData, limits.LimitExceeded):
        total = None
    return jsonify({"success": True, "session": session_to_dict(session, total_bars=total)})


@platform_bp.route("/paper/<int:session_id>/stop", methods=["POST"])
@auth_required
def api_paper_stop(session_id: int):
    session = (
        g.db.query(PaperSession)
        .filter_by(id=session_id, user_id=g.user.id)
        .first()
    )
    if not session:
        return jsonify({"success": False, "error": "Session not found"}), 404
    data = request.get_json(silent=True)
    reason = data.get("reason") if isinstance(data, dict) else None
    return _stopped_response(session, lambda db, row: stop_paper_session(db, row, reason=reason))


def _stopped_response(session, operation):
    try:
        return jsonify(success=True, session=operation(g.db, session))
    except StepLeaseLost:
        return jsonify(success=False, error="Order reconciliation already in progress"), 409
    except (BrokerError, ValueError) as error:
        return jsonify(success=False, error=sanitize_broker_message(str(error))), 400


# --- Phase 2: research, watchlists, marketplace ---


@platform_bp.route("/research/optimize", methods=["POST"])
@optional_auth
@rate_limited
@limits.bounded
def api_optimize():
    data = request.json or {}
    try:
        spec = _resolve_spec(g.db, data, g.user)
        if data.get("risk"):
            spec = validate_spec(merge_risk_into_spec(spec, data["risk"]))
        grid = data.get("param_grid") or {}
        full, cadence = _research_frame(data, [spec])
        frame, dataset = development(g.db, g.user, full, [spec])
        result = run_grid_search(
            frame,
            spec,
            grid,
            initial_capital=float(data.get("initial_capital", 100000)),
            commission=float(data.get("commission", 0.001)),
            objective=data.get("objective", "sharpe_ratio"),
            max_candidates=data.get("max_candidates", limits.MAX_GRID),
            cadence_meta=cadence,
            request_timeframe=data.get("timeframe"),
        )
        if g.user:
            family = family_hash(spec)
            for row in result["results"]:
                add_trial(g.db, g.user.id, family, dataset, "grid", result["objective"], row,
                          exposed=len(frame) == len(full))
            g.db.commit()
            result.update(trial_summary(g.db, g.user.id, family))
        return jsonify({"success": True, **result})
    except (ValueError, DSLValidationError, KeyError, MarketDataError) as e:
        return jsonify({"success": False, "error": str(e)}), 400


@platform_bp.route("/research/walk-forward", methods=["POST"])
@optional_auth
@rate_limited
@limits.bounded
def api_walk_forward():
    data = request.json or {}
    try:
        spec = _resolve_spec(g.db, data, g.user)
        if data.get("risk"):
            spec = validate_spec(merge_risk_into_spec(spec, data["risk"]))
        full, cadence = _research_frame(data, [spec])
        frame, dataset = development(g.db, g.user, full, [spec])
        objective = data.get("objective", "sharpe_ratio")

        def record(row):
            if g.user:
                add_trial(g.db, g.user.id, family_hash(spec), dataset, "legacy_walk", objective, row,
                          exposed=len(frame) == len(full))

        result = walk_forward(
            frame,
            spec,
            record=record,
            n_windows=data.get("n_windows", 4),
            train_ratio=float(data.get("train_ratio", 0.7)),
            mode=data.get("mode", "rolling"),
            param_grid=data.get("param_grid"),
            initial_capital=float(data.get("initial_capital", 100000)),
            commission=float(data.get("commission", 0.001)),
            objective=objective,
            cadence_meta=cadence,
            request_timeframe=data.get("timeframe"),
        )
        if g.user:
            g.db.commit()
            result.update(trial_summary(g.db, g.user.id, family_hash(spec)))
        return jsonify({"success": True, **result})
    except (ValueError, DSLValidationError, KeyError, MarketDataError) as e:
        return jsonify({"success": False, "error": str(e)}), 400


@platform_bp.route("/research/compare", methods=["POST"])
@optional_auth
@rate_limited
@limits.bounded
def api_compare():
    data = request.json or {}
    items = data.get("strategies") or data.get("items") or []
    if len(items) < 2:
        return jsonify({"success": False, "error": "Provide at least 2 strategies to compare"}), 400
    try:
        resolved = [_resolve_spec(g.db, item, g.user) for item in items]
        specs = resolved if g.user else []
        full, cadence = _research_frame(data, resolved)
        frame, dataset = development(g.db, g.user, full, specs)
        result = compare_strategies(
            frame,
            [{**item, "spec":s} for item,s in zip(items,resolved)],
            initial_capital=float(data.get("initial_capital", 100000)),
            commission=float(data.get("commission", 0.001)),
            cadence_meta=cadence,
            request_timeframe=data.get("timeframe"),
        )
        for spec, row in zip(specs, result["results"]):
            add_trial(g.db, g.user.id, family_hash(spec), dataset, "compare", "sharpe_ratio",
                      {**row, "objective_value": row.get("metrics", {}).get("sharpe_ratio")},
                      exposed=len(frame) == len(full))
        if specs:
            g.db.commit()
        return jsonify({"success": True, **result})
    except (ValueError, KeyError, TypeError, MarketDataError) as e:
        return jsonify({"success": False, "error": str(e)}), 400


@platform_bp.route("/research/sizing-preview", methods=["POST"])
@optional_auth
@rate_limited
@limits.bounded
def api_sizing_preview():
    """Preview shares for volatility_target / risk_percent / percent_equity / fixed_shares."""
    data = request.json or {}
    try:
        equity = float(data.get("equity", data.get("initial_capital", 100000)))
        spec = data.get("spec") if isinstance(data.get("spec"), dict) else {}
        sizing_blob = {**(spec.get("sizing") or {}), **(data.get("sizing") or {})}
        mode = data.get("mode") or sizing_blob.get("mode") or "percent_equity"
        if mode not in ("percent_equity", "fixed_shares", "risk_percent", "volatility_target"):
            raise ValueError("Unsupported sizing mode")
        value = data.get("value")
        if value is None:
            default_value = {"percent_equity": 95, "volatility_target": 20}.get(mode, 1)
            value = sizing_blob.get("value", default_value)
        value = float(value)
        if mode == "volatility_target":
            override = data.get("target_annual_vol", sizing_blob.get("target_annual_vol"))
            if override is not None:
                value = float(override)
        atr_period = int(data.get("atr_period", sizing_blob.get("atr_period", 14)))
        atr_stop_mult = float(data.get("atr_stop_mult", sizing_blob.get("atr_stop_mult", 2.0)))
        max_leverage = float(data.get("max_leverage", sizing_blob.get("max_leverage", 1.0)))
        stop_loss_pct = data.get("stop_loss_pct")
        if stop_loss_pct is None:
            stop_loss_pct = (data.get("constraints") or spec.get("constraints") or {}).get("stop_loss_pct")
        stop_loss_pct = float(stop_loss_pct) if stop_loss_pct is not None else None

        price = data.get("price")
        atr = data.get("atr")
        needs_atr = atr is None and cadence_requires_timeframe(mode, stop_loss_pct)
        needs_frame = price is None or needs_atr
        market_meta = None
        if needs_frame:
            if data.get("adjusted", False) is not False:
                raise ValueError("Share sizing requires unadjusted prices.")
            df, market_meta = _load_frame_for_request({**data, "adjusted": False}, spec=spec)
            if df.empty:
                raise ValueError("No bars available for sizing")
            if g.user:
                resolved = spec if spec.get("indicators") else None
                if resolved is None:
                    try:
                        resolved = _resolve_spec(g.db, data, g.user)
                    except ValueError:
                        resolved = None
                df = _development_frame(df, market_meta, resolved)
            confirmed = last_tradable_row(df)
            if confirmed is None and (price is None or needs_atr):
                raise ValueError("No confirmed close available for sizing")
            if price is None:
                price = float(confirmed["close"])
            if needs_atr:
                timeframe = resolve_sizing_timeframe(meta=market_meta, request_timeframe=data.get("timeframe"))
                vol_frame = df.loc[: confirmed.name]
                series = daily_instrument_vol_series(vol_frame, period=atr_period, timeframe=timeframe)
                atr = float(series.iloc[-1]) if len(series) and series.notna().iloc[-1] else 0.0
        price = float(price)

        result = preview_sizing(
            mode=mode,
            equity=equity,
            price=price,
            value=value,
            atr=float(atr) if atr is not None else None,
            stop_loss_pct=stop_loss_pct,
            atr_stop_mult=atr_stop_mult,
            max_leverage=max_leverage,
        )
        return jsonify({
            "success": True,
            "market_data": market_meta,
            "sizing": {
                "mode": result.mode,
                "shares": result.shares,
                "notional": result.notional,
                "equity_fraction": result.equity_fraction,
                "price": price,
                "atr": atr,
                "detail": result.detail,
            },
        })
    except (ValueError, KeyError, TypeError, MarketDataError) as e:
        return jsonify({"success": False, "error": str(e)}), 400


@platform_bp.route("/research/cost-estimate", methods=["POST"])
@optional_auth
def api_cost_estimate():
    """Round-trip cost and optional annual drag from turnover (Chan/Carver)."""
    data = request.json or {}
    if not isinstance(data, dict):
        return json_error("Expected a JSON object")
    try:
        est = estimate_costs(
            product=data.get("product"), buy=data.get("buy"), sell=data.get("sell"), qty=data.get("qty"),
            expected_order_blocks=data.get("expected_order_blocks", 1), daily_icv=data.get("daily_icv"),
            commission=float(data.get("commission", 0.001)),
            slippage=float(data.get("slippage", 0.0005)),
            half_spread=float(data.get("half_spread", 0.0)),
            turnover_per_year=float(data["turnover_per_year"]) if data.get("turnover_per_year") is not None else None,
            notional=float(data["notional"]) if data.get("notional") is not None else None,
        )
        return jsonify({
            "success": True,
            "warnings": est.detail.get("warnings", []),
            "costs": {
                "round_trip_fraction": est.round_trip_fraction,
                "round_trip_bps": est.round_trip_bps,
                "annual_drag_fraction": est.annual_drag_fraction,
                "detail": est.detail,
            },
        })
    except (ValueError, TypeError) as e:
        return jsonify({"success": False, "error": str(e)}), 400


@platform_bp.route("/watchlists", methods=["GET"])
@auth_required
def api_watchlists():
    rows = (
        g.db.query(Watchlist)
        .filter_by(user_id=g.user.id)
        .order_by(Watchlist.updated_at.desc())
        .all()
    )
    return jsonify({
        "success": True,
        "watchlists": [
            {"id": w.id, "name": w.name, "symbols": w.symbols()}
            for w in rows
        ],
    })


@platform_bp.route("/watchlists", methods=["POST"])
@auth_required
def api_create_watchlist():
    data = request.json or {}
    if not isinstance(data, dict) or not isinstance(data.get("name", ""), str):
        return json_error("Expected an object with a watchlist name and symbols.")
    name = (data.get("name") or "").strip() or "My Watchlist"
    try:
        symbols = validate_symbols(data.get("symbols", ["BANKNIFTY", "NIFTY", "FINNIFTY"]))
    except ValueError as exc:
        return json_error(exc)
    wl = Watchlist(user_id=g.user.id, name=name, symbols_json=json.dumps(symbols))
    g.db.add(wl)
    g.db.commit()
    g.db.refresh(wl)
    return jsonify({"success": True, "watchlist": {"id": wl.id, "name": wl.name, "symbols": wl.symbols()}})


@platform_bp.route("/watchlists/<int:watchlist_id>", methods=["PUT"])
@auth_required
def api_update_watchlist(watchlist_id: int):
    wl = g.db.query(Watchlist).filter_by(id=watchlist_id, user_id=g.user.id).first()
    if not wl:
        return jsonify({"success": False, "error": "Not found"}), 404
    data = request.json or {}
    if not isinstance(data, dict) or not isinstance(data.get("name", ""), str):
        return json_error("Expected an object with a watchlist name and symbols.")
    if data.get("name"):
        wl.name = data["name"].strip()
    if "symbols" in data:
        try:
            symbols = validate_symbols(data["symbols"])
        except ValueError as exc:
            return json_error(exc)
        wl.symbols_json = json.dumps(symbols)
    g.db.commit()
    return jsonify({"success": True, "watchlist": {"id": wl.id, "name": wl.name, "symbols": wl.symbols()}})


@platform_bp.route("/watchlists/<int:watchlist_id>/run", methods=["POST"])
@auth_required
@rate_limited
@limits.bounded
def api_watchlist_run(watchlist_id: int):
    """Run independent single-asset simulations, not a portfolio or a ranking of shared data."""
    from ..backtest_engine import run_backtest
    from ..performance import calculate_metrics

    wl = g.db.query(Watchlist).filter_by(id=watchlist_id, user_id=g.user.id).first()
    if not wl:
        return jsonify({"success": False, "error": "Not found"}), 404
    data = request.json or {}
    if not isinstance(data, dict):
        return json_error("Expected a JSON object.")
    try:
        if "strategy_id" in data:
            if type(data["strategy_id"]) is not int:
                return json_error("strategy_id must be an integer.")
            if not g.db.query(StrategyRecord).filter_by(id=data["strategy_id"], user_id=g.user.id).first():
                return json_error("Strategy not found", 404)
        spec = _resolve_spec(g.db, data, g.user)
        if data.get("risk"):
            spec = validate_spec(merge_risk_into_spec(spec, data["risk"]))
        capital = float(data.get("initial_capital", 100000))
        costs = {k: float(data[k]) for k in ("commission", "slippage", "half_spread") if k in data}
        if not math.isfinite(capital) or capital <= 0 or any(not 0 <= x < 1 for x in costs.values()):
            raise ValueError("Use positive capital and non-negative costs below 1.")
        panel = _requested_panel(wl.symbols(), data, spec=spec, replay=True)
    except (TypeError, ValueError, KeyError, MarketDataError) as exc:
        return json_error(exc)

    warnings = ["Shared CSV replay: results are not independent instrument histories."] if panel.shared_series else []
    per_symbol = []
    for sym in panel.symbols:
        limits.remaining()
        meta = panel.meta[sym]
        row = {"symbol": sym, "provider": meta["resolved_provider"], "market_data": meta,
               "note": warnings[0] if warnings else None}
        per_symbol.append(row)
        if "error" in meta:
            row["error"] = meta["error"]
            continue
        try:
            df = panel.frame(sym)
            if panel.available[sym].sum() != len(df) or not panel.tradable[sym].any():
                raise ValueError("Invalid OHLC or no eligible bars; inspect market data quality.")
            df = _development_frame(df, meta, spec)
            risk = RiskConfig.from_spec(spec)
            if "half_spread" in costs:
                risk.half_spread = costs["half_spread"]
            risk.bind_frame_cadence(df, spec=spec, meta=meta, request_timeframe=data.get("timeframe"))
            result = run_backtest(df, DSLStrategy(spec=spec), initial_capital=capital, risk=risk, **costs)
            metrics = calculate_metrics(result)
            row["metrics"] = {
                "total_return_pct": float(result.total_return_pct),
                "sharpe_ratio": float(metrics.sharpe_ratio or 0),
                "max_drawdown_pct": float(metrics.max_drawdown_pct or 0),
                "total_trades": int(metrics.total_trades),
            }
            add_trial(g.db, g.user.id, family_hash(spec), meta["dataset_id"], "watchlist", "sharpe_ratio",
                      {"params": {"symbol": sym}, "objective_value": row["metrics"]["sharpe_ratio"]},
                      exposed=not meta["development_only"])
        except (ValueError, KeyError, ArithmeticError) as exc:
            row["error"] = str(exc)
    g.db.commit()
    if all("error" in row for row in per_symbol):
        status = 503 if any(info.get("status") == 503 for info in panel.meta.values()) else 422
        return jsonify(success=False, error="No watchlist simulation succeeded.", results=per_symbol,
                       warnings=warnings, shared_series=panel.shared_series), status
    return jsonify({
        "success": True,
        "watchlist_id": wl.id,
        "spec_name": spec.get("name"),
        "shared_series": panel.shared_series,
        "warnings": warnings,
        "results": per_symbol,
    })


@platform_bp.route("/library/<path:target_id>/fork", methods=["POST"])
@auth_required
def api_fork_strategy(target_id: str):
    data = request.json or {}
    try:
        if target_id.startswith("user_"):
            sid = int(target_id.split("_", 1)[1])
            src = g.db.query(StrategyRecord).filter_by(id=sid).first()
            if not src or (src.user_id != g.user.id and not src.is_public):
                return jsonify({"success": False, "error": "Not found"}), 404
            spec = src.spec()
            name = data.get("name") or f"{src.name} (fork)"
            desc = src.description
            nl = src.natural_language
            tags = json.loads(src.tags_json or "[]")
        else:
            item = get_builtin(target_id)
            spec = item["spec"]
            name = data.get("name") or f"{item['name']} (fork)"
            desc = item.get("description")
            nl = None
            tags = list(item.get("tags") or [])
        rec = StrategyRecord(
            user_id=g.user.id,
            name=name,
            description=desc or humanize_spec(spec),
            source="fork",
            spec_json=json.dumps(spec),
            natural_language=nl,
            is_public=False,
            tags_json=json.dumps(tags),
            forked_from=target_id,
        )
        g.db.add(rec)
        g.db.commit()
        g.db.refresh(rec)
        return jsonify({
            "success": True,
            "strategy": {
                "id": rec.id,
                "name": rec.name,
                "spec": spec,
                "forked_from": target_id,
            },
        })
    except (KeyError, ValueError) as e:
        return jsonify({"success": False, "error": str(e)}), 400


@platform_bp.route("/library/<path:target_id>/like", methods=["POST"])
@auth_required
def api_like_strategy(target_id: str):
    existing = (
        g.db.query(StrategyLike)
        .filter_by(user_id=g.user.id, target_key=target_id)
        .first()
    )
    if existing:
        return jsonify({"success": True, "liked": True, "already": True})

    g.db.add(StrategyLike(user_id=g.user.id, target_key=target_id))
    if target_id.startswith("user_"):
        try:
            sid = int(target_id.split("_", 1)[1])
            rec = g.db.query(StrategyRecord).filter_by(id=sid).first()
            if rec:
                rec.likes_count = (rec.likes_count or 0) + 1
        except ValueError:
            pass
    g.db.commit()
    likes = g.db.query(StrategyLike).filter_by(target_key=target_id).count()
    return jsonify({"success": True, "liked": True, "likes": likes})
