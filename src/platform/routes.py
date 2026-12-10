"""Flask blueprints for platform APIs."""

from __future__ import annotations

import json
from functools import wraps
from typing import Optional

from flask import Blueprint, g, jsonify, request
from sqlalchemy.orm import Session

from .auth import authenticate, create_token, get_bearer_user, register_user, user_to_dict
from .db import BacktestRun, PaperSession, StrategyRecord, get_session, init_db
from .dsl import DSLValidationError, humanize_spec, spec_to_python_stub, validate_spec
from .dsl_strategy import DSLStrategy
from .library import builtin_strategies, get_builtin
from .nl import MAX_NL_CHARS, compile_natural_language
from .marketdata.base import MarketDataError
from .marketdata.service import MarketDataRequest, load_market_frame, provider_status
from .paper import session_to_dict, start_paper_session, step_paper_session
from .sanitize import sanitize_text

MAX_PAPER_BARS_PER_STEP = 100
MAX_LIBRARY_PUBLIC = 50

platform_bp = Blueprint("platform", __name__, url_prefix="/api")


def with_db(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        db = get_session()
        try:
            g.db = db
            return fn(*args, **kwargs)
        finally:
            db.close()

    return wrapper


def auth_required(fn):
    @wraps(fn)
    @with_db
    def wrapper(*args, **kwargs):
        user = get_bearer_user(g.db)
        if not user:
            return jsonify({"success": False, "error": "Authentication required"}), 401
        g.user = user
        return fn(*args, **kwargs)

    return wrapper


def optional_auth(fn):
    @wraps(fn)
    @with_db
    def wrapper(*args, **kwargs):
        g.user = get_bearer_user(g.db)
        return fn(*args, **kwargs)

    return wrapper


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
    builtins = builtin_strategies()
    public_user = []
    rows = (
        g.db.query(StrategyRecord)
        .filter(StrategyRecord.is_public.is_(True))
        .order_by(StrategyRecord.updated_at.desc())
        .limit(MAX_LIBRARY_PUBLIC)
        .all()
    )
    for r in rows:
        public_user.append(
            {
                "id": f"user_{r.id}",
                "db_id": r.id,
                "name": sanitize_text(r.name, 120),
                "description": sanitize_text(r.description, 1000),
                "tags": ["community"],
                "source": "user",
                "is_public": True,
                "spec": r.spec(),
                "natural_language": sanitize_text(r.natural_language, MAX_NL_CHARS),
            }
        )
    mine = []
    if g.user:
        for r in (
            g.db.query(StrategyRecord)
            .filter_by(user_id=g.user.id)
            .order_by(StrategyRecord.updated_at.desc())
            .limit(100)
            .all()
        ):
            mine.append(
                {
                    "id": f"user_{r.id}",
                    "db_id": r.id,
                    "name": sanitize_text(r.name, 120),
                    "description": sanitize_text(r.description, 1000),
                    "tags": ["mine"],
                    "source": r.source,
                    "is_public": r.is_public,
                    "spec": r.spec(),
                    "natural_language": sanitize_text(r.natural_language, MAX_NL_CHARS),
                }
            )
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

    rec = StrategyRecord(
        user_id=g.user.id,
        name=sanitize_text(data.get("name") or spec.get("name") or "Untitled", 120),
        description=sanitize_text(data.get("description") or humanize_spec(spec), 1000),
        source=sanitize_text(data.get("source") or "dsl", 32),
        spec_json=json.dumps(spec),
        natural_language=sanitize_text(data.get("natural_language"), MAX_NL_CHARS) or None,
        is_public=bool(data.get("is_public", False)),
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


def _load_frame_for_request(data: dict, spec: Optional[dict] = None):
    req = MarketDataRequest.from_mapping(data, spec=spec)
    return load_market_frame(req)


def _frame_for_session(session: PaperSession):
    meta = session.meta() if hasattr(session, "meta") else json.loads(session.meta_json or "{}")
    req = MarketDataRequest(
        source=meta.get("resolved_source") or meta.get("source") or "csv",
        provider=meta.get("resolved_provider") or meta.get("provider"),
        symbol=meta.get("symbol"),
        timeframe=meta.get("timeframe") or "1d",
        lookback=int(meta.get("lookback") or 180),
        start=meta.get("start"),
        end=meta.get("end"),
    )
    return load_market_frame(req)


@platform_bp.route("/marketdata/providers", methods=["GET"])
def api_marketdata_providers():
    return jsonify({"success": True, **provider_status()})


@platform_bp.route("/marketdata/ohlcv", methods=["GET", "POST"])
def api_marketdata_ohlcv():
    data = request.json if request.method == "POST" else (request.args.to_dict() or {})
    try:
        df, meta = _load_frame_for_request(data)
    except (MarketDataError, ValueError) as e:
        return jsonify({"success": False, "error": str(e)}), 400
    rows = df.tail(int(data.get("limit") or 500)).copy()
    rows["date"] = rows["date"].astype(str)
    return jsonify(
        {
            "success": True,
            "meta": meta,
            "bars": rows.to_dict(orient="records"),
            "count": len(df),
        }
    )


@platform_bp.route("/backtest/dsl", methods=["POST"])
@optional_auth
def api_backtest_dsl():
    """Run backtest for a DSL Spec using shared engine."""
    from .rate_limit import BACKTEST_LIMITER, client_key

    # Import lazily to avoid circular imports with api_server helpers
    from ..api_server import serialize_backtest_result
    from ..backtest_engine import run_backtest
    from ..data_loader import DataLoader
    from ..performance import calculate_metrics

    scope = f"user:{g.user.id}" if g.user else f"ip:{client_key()}"
    if not BACKTEST_LIMITER.allow(f"dsl:{scope}"):
        return jsonify({"success": False, "error": "Too many backtests; try again shortly."}), 429

    data = request.json or {}
    try:
        spec = _resolve_spec(g.db, data, g.user)
        df, market_meta = _load_frame_for_request(data, spec=spec)
    except (ValueError, DSLValidationError, KeyError, MarketDataError) as e:
        return jsonify({"success": False, "error": str(e)}), 400

    timeframe = DataLoader().detect_timeframe(df)
    strategy = DSLStrategy(spec=spec, data_timeframe=timeframe)
    initial_capital = float(data.get("initial_capital", 100000))
    commission = float(data.get("commission", 0.001))
    result = run_backtest(df, strategy, initial_capital=initial_capital, commission=commission)
    metrics = calculate_metrics(result)
    payload = serialize_backtest_result(result, metrics, initial_capital)

    if g.user:
        run = BacktestRun(
            user_id=g.user.id,
            strategy_id=data.get("strategy_id"),
            strategy_name=strategy.name,
            params_json=json.dumps({"spec": spec, "market_data": market_meta}),
            metrics_json=json.dumps(payload.get("metrics") or {}),
            summary_json=json.dumps(payload.get("summary") or {}),
        )
        g.db.add(run)
        g.db.commit()
        payload["run_id"] = run.id

    payload["spec"] = spec
    payload["explanation"] = humanize_spec(spec)
    payload["market_data"] = market_meta
    return jsonify(payload)


@platform_bp.route("/paper/start", methods=["POST"])
@auth_required
def api_paper_start():
    data = request.json or {}
    try:
        spec = _resolve_spec(g.db, data, g.user)
        df, market_meta = _load_frame_for_request(data, spec=spec)
    except (ValueError, DSLValidationError, KeyError, MarketDataError) as e:
        return jsonify({"success": False, "error": str(e)}), 400

    session = start_paper_session(
        g.db,
        user_id=g.user.id,
        df=df,
        spec=spec,
        strategy_id=data.get("strategy_id"),
        initial_capital=float(data.get("initial_capital", 100000)),
        commission=float(data.get("commission", 0.001)),
        market_meta=market_meta,
    )
    return jsonify({"success": True, "session": session_to_dict(session, total_bars=len(df))})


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
    try:
        df, market_meta = _frame_for_session(session)
        # Persist refreshed live meta (bar count may grow as new candles arrive).
        merged = {**(session.meta() if hasattr(session, "meta") else {}), **market_meta}
        session.meta_json = json.dumps(merged)
        live = market_meta.get("resolved_source") == "live"
        payload = step_paper_session(
            g.db,
            session,
            df,
            bars=bars,
            exhaust_completes=not live,
        )
        return jsonify({"success": True, "session": payload})
    except (ValueError, MarketDataError) as e:
        return jsonify({"success": False, "error": str(e)}), 400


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
    try:
        df, _meta = _frame_for_session(session)
        total = len(df)
    except MarketDataError:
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
    session.status = "stopped"
    g.db.commit()
    return jsonify({"success": True, "session": session_to_dict(session)})
