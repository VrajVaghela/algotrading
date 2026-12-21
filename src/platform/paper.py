"""Paper / live trading sessions — same DSL path; live places broker orders when opted in."""

from __future__ import annotations

import json
import os
import secrets
from datetime import datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
from sqlalchemy.orm import Session

from ..backtest_engine import BacktestEngine, Position
from .broker.base import BrokerError, BrokerTimeoutError, OrderResult, sanitize_broker_message
from .broker.factory import get_broker, require_kill_switch
from .broker.service import quantity_from_notional, reconcile_order, submit_and_reconcile
from .db import PaperSession
from .dsl_strategy import DSLStrategy, _compute_indicators, eval_expression
from .risk import RiskConfig

STALE_STEP_SECONDS = int(os.environ.get("PAPER_STEP_STALE_SECONDS") or "45")


def _serialize_position(pos: Optional[Position]) -> Optional[dict]:
    if pos is None:
        return None
    return {
        "entry_date": str(pos.entry_date),
        "entry_price": pos.entry_price,
        "shares": pos.shares,
        "side": pos.side,
        "stop_price": pos.stop_price,
        "take_price": pos.take_price,
    }


def _execution_mode(meta: Dict[str, Any]) -> str:
    mode = str(meta.get("execution_mode") or "paper").strip().lower()
    return "live" if mode == "live" else "paper"


def _broker_id(meta: Dict[str, Any]) -> Optional[str]:
    bid = meta.get("broker") or meta.get("broker_provider")
    if not bid:
        return None
    bid = str(bid).strip().lower()
    return None if bid in ("", "auto") else bid


def _ist(value: Any) -> pd.Timestamp:
    ts = pd.to_datetime(value)
    if getattr(ts, "tzinfo", None) is None:
        return ts.tz_localize("Asia/Kolkata")
    return ts.tz_convert("Asia/Kolkata")


def _bar_key(value: Any) -> str:
    return str(_ist(value))


def _bar_after(key: Any, watermark: Any) -> bool:
    if watermark is None or watermark == "":
        return True
    return _ist(key) > _ist(watermark)


def _weekly_period_close(bar_ts: Any) -> pd.Timestamp:
    """NSE weekly candle closes Friday 15:30 IST of the week containing the stamp."""
    bar = _ist(bar_ts)
    monday = (bar - pd.Timedelta(days=int(bar.weekday()))).normalize()
    friday = monday + pd.Timedelta(days=4)
    close = datetime.combine(friday.date(), time(15, 30))
    return pd.Timestamp(close).tz_localize("Asia/Kolkata")


def bar_is_complete(ts: Any, timeframe: str = "1d", *, now: Optional[pd.Timestamp] = None) -> bool:
    now = now or pd.Timestamp.now(tz="Asia/Kolkata")
    tf = (timeframe or "1d").lower()
    bar = _ist(ts)
    if tf in ("1w", "1wk", "week"):
        return now > _weekly_period_close(bar)
    if tf in ("1d", "day"):
        if bar.date() < now.date():
            return True
        if bar.date() > now.date():
            return False
        close = pd.Timestamp(datetime.combine(bar.date(), time(15, 30))).tz_localize("Asia/Kolkata")
        return now > close
    # Intraday completeness is decided by dropping the newest forming bar.
    return True


def completed_bar_count(df: pd.DataFrame, timeframe: str = "1d") -> int:
    """Count candles whose interval has actually closed. Drop still-forming tail bars."""
    if df is None or len(df) == 0:
        return 0
    tf = (timeframe or "1d").lower()
    now = pd.Timestamp.now(tz="Asia/Kolkata")
    if tf in ("1d", "day", "1w", "1wk", "week"):
        n = len(df)
        while n > 0 and not bar_is_complete(df.iloc[n - 1]["date"], tf, now=now):
            n -= 1
        return n
    # Intraday: treat the newest bar as forming.
    return max(0, len(df) - 1)


def latest_completed_index(df: pd.DataFrame, timeframe: str = "1d") -> Optional[int]:
    """Index of the completed bar with the newest timestamp (rolling windows)."""
    completed = completed_bar_count(df, timeframe)
    if completed <= 0:
        return None
    best_i = 0
    best_ts = _ist(df.iloc[0]["date"])
    for i in range(1, completed):
        ts = _ist(df.iloc[i]["date"])
        if ts >= best_ts:
            best_ts = ts
            best_i = i
    return best_i


def live_bar_is_fresh(ts: Any, timeframe: str = "1d") -> bool:
    """Refuse stale completed candles even when they are newer than the watermark."""
    bar = _ist(ts)
    now = pd.Timestamp.now(tz="Asia/Kolkata")
    tf = (timeframe or "1d").lower()
    if tf in ("1w", "1wk", "week"):
        max_age = int(os.environ.get("LIVE_WEEKLY_BAR_MAX_AGE_DAYS") or "10")
        age = (now.date() - _weekly_period_close(bar).date()).days
        return 0 <= age <= max_age
    if tf in ("1d", "day"):
        max_age = int(os.environ.get("LIVE_BAR_MAX_AGE_DAYS") or "5")
        age = (now.date() - bar.date()).days
        return 0 <= age <= max_age
    max_age_min = int(os.environ.get("LIVE_BAR_MAX_AGE_MINUTES") or "30")
    age_min = (now - bar).total_seconds() / 60.0
    return 0 <= age_min <= max_age_min


def _live_predicates(df: pd.DataFrame, spec: dict):
    """Evaluate entry/exit on the live frame using the session position, not historical edges."""
    data = _compute_indicators(df.copy(), spec)
    frame = {
        "open": data["open"],
        "high": data["high"],
        "low": data["low"],
        "close": data["close"],
        "volume": data["volume"] if "volume" in data.columns else pd.Series(0, index=data.index),
        "stop_pct": pd.Series(0.0, index=data.index),
        "take_pct": pd.Series(0.0, index=data.index),
    }
    for ind in spec.get("indicators") or []:
        iid = ind["id"]
        if iid in data.columns:
            frame[iid] = data[iid]
    entry_expr = ((spec.get("entry") or {}).get("long")) or ""
    exit_expr = ((spec.get("exit") or {}).get("long")) or ""
    long_entry = (
        eval_expression(entry_expr, frame, data.index)
        if entry_expr
        else pd.Series(False, index=data.index)
    )
    long_exit = (
        eval_expression(exit_expr, frame, data.index)
        if exit_expr
        else pd.Series(False, index=data.index)
    )
    return data, long_entry, long_exit


def require_live_fixed_sizing(spec: Dict[str, Any]) -> None:
    """Live broker orders keep PR #10 percent-equity sizing and the cash cap."""
    risk = RiskConfig.from_spec(spec)
    mode = (risk.sizing_mode or "percent_equity").lower()
    if mode != "percent_equity":
        raise ValueError(
            "Live broker execution supports percent_equity sizing only. "
            "Volatility-target, risk-percent, fixed-share sizing, and ATR stops "
            "are not available in live mode."
        )


def require_live_market(meta: Dict[str, Any]) -> None:
    source = str(meta.get("resolved_source") or meta.get("source") or "").lower()
    if source != "live":
        raise BrokerError(
            "Live execution requires a live India market-data feed. "
            "CSV / upload replay cannot drive real orders."
        )


def start_paper_session(
    db: Session,
    user_id: int,
    df: pd.DataFrame,
    spec: dict,
    *,
    strategy_id: Optional[int] = None,
    initial_capital: float = 100000.0,
    commission: float = 0.001,
    slippage: float = 0.0005,
    half_spread: Optional[float] = None,
    market_meta: Optional[Dict[str, Any]] = None,
) -> PaperSession:
    strategy = DSLStrategy(spec=spec)
    meta = dict(market_meta or {})
    meta.setdefault("bars_at_start", len(df))
    meta.setdefault("execution_mode", "paper")
    # None → use Spec; explicit request value wins (including 0).
    if half_spread is None:
        meta["half_spread"] = float(RiskConfig.from_spec(spec).half_spread or 0.0)
    else:
        meta["half_spread"] = float(half_spread)
    bar_index = 0
    if _execution_mode(meta) == "live":
        require_live_market(meta)
        require_live_fixed_sizing(spec)
        timeframe = str(meta.get("timeframe") or (spec.get("universe") or {}).get("timeframe") or "1d")
        # Warm up on historical lookback; do not trade those bars.
        bar_index = completed_bar_count(df, timeframe)
        meta["warmup_bars"] = bar_index
        meta["peak_equity"] = initial_capital
        meta["halted"] = False
        latest = latest_completed_index(df, timeframe)
        if latest is not None:
            meta["last_acted_bar"] = _bar_key(df.iloc[latest]["date"])
    session = PaperSession(
        user_id=user_id,
        strategy_id=strategy_id,
        strategy_name=strategy.name,
        spec_json=json.dumps(spec),
        status="active",
        initial_capital=initial_capital,
        cash=initial_capital,
        equity=initial_capital,
        bar_index=bar_index,
        position_json="null",
        fills_json="[]",
        equity_json="[]",
        commission=commission,
        slippage=slippage,
        meta_json=json.dumps(meta),
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return session


def _step_is_stale(session: PaperSession) -> bool:
    updated = session.updated_at or session.created_at
    if updated is None:
        return True
    if getattr(updated, "tzinfo", None) is not None:
        updated = updated.replace(tzinfo=None)
    return datetime.utcnow() - updated >= timedelta(seconds=STALE_STEP_SECONDS)


def _new_step_lease() -> str:
    return secrets.token_hex(16)


class StepLeaseLost(Exception):
    """This worker no longer owns the step. Callers must not write session state."""


def holds_step_lease(db: Session, session: PaperSession, lease: Optional[str]) -> bool:
    if not lease:
        return True
    row = (
        db.query(PaperSession.status, PaperSession.step_lease)
        .filter_by(id=session.id)
        .first()
    )
    return bool(row and row.status == "stepping" and row.step_lease == lease)


def require_step_lease(db: Session, session: PaperSession, lease: Optional[str]) -> None:
    if not holds_step_lease(db, session, lease):
        raise StepLeaseLost("Step lease lost; refusing to submit or commit this worker's orders")


def commit_owned_session(
    db: Session,
    session: PaperSession,
    lease: Optional[str],
    values: Dict[str, Any],
) -> None:
    """Persist session fields only while this lease still owns the stepping row."""
    payload = dict(values)
    payload["updated_at"] = datetime.utcnow()
    if not lease:
        for key, value in payload.items():
            setattr(session, key, value)
        db.commit()
        return
    # Drop dirty ORM state so a later flush cannot bypass the lease predicate.
    db.expire(session)
    updated = (
        db.query(PaperSession)
        .filter(
            PaperSession.id == session.id,
            PaperSession.status == "stepping",
            PaperSession.step_lease == lease,
        )
        .update(payload, synchronize_session=False)
    )
    if updated != 1:
        db.rollback()
        raise StepLeaseLost("Step lease lost; no writes applied")
    db.commit()
    db.refresh(session)


def claim_session_for_step(db: Session, session_id: int, user_id: int) -> Optional[PaperSession]:
    """Serialize steps with compare-and-set. Recover an abandoned lease exclusively."""
    lease = _new_step_lease()
    now = datetime.utcnow()
    claimed = (
        db.query(PaperSession)
        .filter_by(id=session_id, user_id=user_id, status="active")
        .update(
            {"status": "stepping", "updated_at": now, "step_lease": lease},
            synchronize_session=False,
        )
    )
    db.commit()
    if claimed:
        return db.query(PaperSession).filter_by(id=session_id, user_id=user_id).first()

    session = db.query(PaperSession).filter_by(id=session_id, user_id=user_id).first()
    if not session or session.status != "stepping" or not _step_is_stale(session):
        return None
    observed_updated = session.updated_at
    observed_lease = session.step_lease
    q = db.query(PaperSession).filter(
        PaperSession.id == session_id,
        PaperSession.user_id == user_id,
        PaperSession.status == "stepping",
        PaperSession.updated_at == observed_updated,
    )
    if observed_lease is None:
        q = q.filter(PaperSession.step_lease.is_(None))
    else:
        q = q.filter(PaperSession.step_lease == observed_lease)
    recovered = q.update(
        {"updated_at": now, "step_lease": lease},
        synchronize_session=False,
    )
    db.commit()
    if not recovered:
        return None
    return db.query(PaperSession).filter_by(id=session_id, user_id=user_id).first()


def release_session_step(db: Session, session: PaperSession, lease: Optional[str] = None) -> None:
    """Release a step only if this worker still owns the lease. Lost leases write nothing."""
    if not lease:
        db.refresh(session)
        if session.status == "stepping":
            session.status = "active"
            session.step_lease = None
            db.commit()
        return
    db.expire(session)
    updated = (
        db.query(PaperSession)
        .filter(
            PaperSession.id == session.id,
            PaperSession.status == "stepping",
            PaperSession.step_lease == lease,
        )
        .update(
            {"status": "active", "step_lease": None, "updated_at": datetime.utcnow()},
            synchronize_session=False,
        )
    )
    if updated != 1:
        db.rollback()
        return
    db.commit()


def _persist_meta(session: PaperSession, meta: Dict[str, Any]) -> None:
    session.meta_json = json.dumps(meta)


def _apply_live_fill(
    engine: BacktestEngine,
    *,
    date: Any,
    side: str,
    quantity: int,
    price: float,
) -> None:
    qty = int(quantity)
    if qty <= 0:
        return
    px = float(price)
    if side == "BUY":
        commission_cost = qty * px * engine.commission
        engine.cash -= qty * px + commission_cost
        if engine.position is None:
            engine.position = Position(
                entry_date=date,
                entry_price=px,
                shares=float(qty),
                side="LONG",
            )
        else:
            total = engine.position.shares + qty
            engine.position.entry_price = (
                (engine.position.entry_price * engine.position.shares) + (px * qty)
            ) / total
            engine.position.shares = total
    elif side == "SELL" and engine.position is not None:
        sell_qty = min(qty, int(round(float(engine.position.shares))))
        proceeds = sell_qty * px
        commission_cost = proceeds * engine.commission
        engine.cash += proceeds - commission_cost
        remaining = float(engine.position.shares) - sell_qty
        if remaining <= 1e-9:
            engine.position = None
        else:
            engine.position.shares = remaining


def _risk_exit_reason(
    engine: BacktestEngine,
    risk: RiskConfig,
    close: float,
    peak_equity: float,
) -> Tuple[Optional[str], float]:
    equity = engine._calculate_equity(close)
    peak = max(peak_equity, equity)
    dd_pct = ((peak - equity) / peak * 100.0) if peak > 0 else 0.0
    if engine.position is None:
        if risk.max_drawdown_pct is not None and dd_pct >= risk.max_drawdown_pct:
            return "MAX_DD", peak
        return None, peak
    entry = float(engine.position.entry_price)
    if engine.position.side == "LONG":
        adverse = (entry - close) / entry * 100.0 if entry else 0.0
        favorable = (close - entry) / entry * 100.0 if entry else 0.0
    else:
        adverse = (close - entry) / entry * 100.0 if entry else 0.0
        favorable = (entry - close) / entry * 100.0 if entry else 0.0
    if risk.max_drawdown_pct is not None and dd_pct >= risk.max_drawdown_pct:
        return "MAX_DD", peak
    stop_price = engine.position.stop_price
    if stop_price is not None:
        if engine.position.side == "LONG" and close <= float(stop_price):
            return "STOP_LOSS", peak
        if engine.position.side == "SHORT" and close >= float(stop_price):
            return "STOP_LOSS", peak
    elif risk.stop_loss_pct is not None and adverse >= risk.stop_loss_pct:
        return "STOP_LOSS", peak
    take_price = engine.position.take_price
    if take_price is not None:
        if engine.position.side == "LONG" and close >= float(take_price):
            return "TAKE_PROFIT", peak
        if engine.position.side == "SHORT" and close <= float(take_price):
            return "TAKE_PROFIT", peak
    elif risk.take_profit_pct is not None and favorable >= risk.take_profit_pct:
        return "TAKE_PROFIT", peak
    return None, peak


def _normalize_broker_side(value: Any) -> Optional[str]:
    text = str(value or "").strip().upper()
    if text in ("BUY", "B"):
        return "BUY"
    if text in ("SELL", "S"):
        return "SELL"
    return None


def order_matches_intent(result: OrderResult, pending: Dict[str, Any]) -> bool:
    """Reject a reconciled broker row that does not belong to this intent."""
    if not result or not pending:
        return False
    if pending.get("order_id") and result.order_id and str(result.order_id) != str(pending.get("order_id")):
        return False
    raw = result.raw or {}
    tag = raw.get("tag") or raw.get("ordertag") or raw.get("orderTag")
    if tag and pending.get("tag") and str(tag) != str(pending.get("tag")):
        return False
    side = _normalize_broker_side(
        raw.get("transaction_type") or raw.get("transactiontype") or raw.get("side")
    )
    if side and pending.get("side") and side != str(pending.get("side")).upper():
        return False
    return True


def _reconcile_pending(meta: Dict[str, Any]) -> Optional[OrderResult]:
    pending = meta.get("pending_order") or None
    if not pending:
        return None
    result = reconcile_order(
        broker=_broker_id(meta),
        order_id=pending.get("order_id"),
        tag=pending.get("tag"),
    )
    if result and not order_matches_intent(result, pending):
        raise BrokerError("Reconciled broker order does not match the pending intent")
    return result


def _fill_delta(pending: Dict[str, Any], result: OrderResult) -> int:
    filled = int(result.filled_quantity or 0)
    settled = int(pending.get("settled_quantity") or 0)
    return max(0, filled - settled)


def _persist_step_outcome(
    db: Session,
    session: PaperSession,
    lease: Optional[str],
    *,
    engine: BacktestEngine,
    fills: List[dict],
    equity_hist: List[dict],
    meta: Dict[str, Any],
    bar_index: int,
    status: str,
    close: float,
    broker_errors: Optional[List[dict]] = None,
) -> None:
    """One fenced write for the step outcome: book, rejection reason, status, lease release."""
    if broker_errors:
        meta = dict(meta)
        meta["last_broker_errors"] = broker_errors[-5:]
    values = {
        "cash": engine.cash,
        "equity": engine._calculate_equity(close),
        "bar_index": bar_index,
        "position_json": json.dumps(_serialize_position(engine.position)),
        "fills_json": json.dumps(fills),
        "equity_json": json.dumps(equity_hist[-500:]),
        "meta_json": json.dumps(meta),
        "status": status,
    }
    if status != "stepping":
        values["step_lease"] = None
    commit_owned_session(db, session, lease, values)


def _settle_fill_delta(
    engine: BacktestEngine,
    pending: Dict[str, Any],
    result: OrderResult,
    *,
    date: Any,
    fills: List[dict],
    close: float,
) -> int:
    filled = int(result.filled_quantity or 0)
    settled_qty = int(pending.get("settled_quantity") or 0)
    delta = max(0, filled - settled_qty)
    avg = float(result.average_price or 0) or float(close or 0)
    cum_notional = float(filled) * avg
    settled_notional = float(pending.get("settled_notional") or 0)
    if delta <= 0:
        pending["settled_quantity"] = max(settled_qty, filled)
        pending["settled_notional"] = max(settled_notional, cum_notional)
        return 0
    delta_notional = cum_notional - settled_notional
    fill_px = (delta_notional / delta) if delta else avg
    if fill_px <= 0:
        fill_px = avg or float(close)
    _apply_live_fill(
        engine,
        date=date,
        side=str(pending.get("side") or "BUY"),
        quantity=delta,
        price=fill_px,
    )
    pending["settled_quantity"] = filled
    pending["settled_notional"] = cum_notional
    fills.append(
        {
            "date": str(date),
            "action": pending.get("side"),
            "close": fill_px,
            "equity": engine._calculate_equity(fill_px),
            "cash": engine.cash,
            "bar_index": pending.get("bar_index"),
            "quantity": delta,
            "broker": result.to_dict(),
        }
    )
    return delta


def _submit_live(
    *,
    meta: Dict[str, Any],
    symbol: str,
    side: str,
    quantity: int,
    session: PaperSession,
    db: Session,
    bar_index: int,
    bar_key: str,
    lease: Optional[str] = None,
) -> OrderResult:
    if quantity <= 0:
        raise BrokerError(f"Refusing live order with non-positive quantity ({quantity})")
    require_kill_switch()
    require_step_lease(db, session, lease)
    product = str(meta.get("broker_product") or "CNC")
    # 20-char broker tag limit; unique per intent so rolling bar indexes cannot collide.
    tag = secrets.token_hex(10)
    intent = {
        "intent_id": tag,
        "tag": tag,
        "side": side,
        "quantity": quantity,
        "bar_index": bar_index,
        "bar_key": bar_key,
        "status": "submitting",
        "order_id": None,
        "settled_quantity": 0,
        "settled_notional": 0.0,
    }
    meta["pending_order"] = intent
    meta["last_acted_bar"] = bar_key
    # Durable intent before broker I/O. The step outcome is persisted once, later.
    commit_owned_session(db, session, lease, {"meta_json": json.dumps(meta), "status": "stepping" if lease else session.status})

    try:
        result = submit_and_reconcile(
            symbol=symbol,
            side=side,
            quantity=quantity,
            broker=_broker_id(meta),
            product=product,
            tag=tag,
        )
    except BrokerTimeoutError:
        require_step_lease(db, session, lease)
        intent["status"] = "uncertain"
        meta["pending_order"] = intent
        raise
    except BrokerError:
        require_step_lease(db, session, lease)
        intent["status"] = "error"
        meta["pending_order"] = intent
        raise

    require_step_lease(db, session, lease)
    if result and not order_matches_intent(result, intent):
        intent["status"] = "mismatch"
        meta["pending_order"] = intent
        raise BrokerError("Broker order does not match the submitted intent")

    # Ack stays in memory until the single terminal write settles fill and position.
    intent["order_id"] = result.order_id
    intent["status"] = result.status or "open"
    intent["filled_quantity"] = int(result.filled_quantity or 0)
    meta["pending_order"] = intent
    return result


def step_paper_session(
    db: Session,
    session: PaperSession,
    df: pd.DataFrame,
    bars: int = 1,
    *,
    exhaust_completes: bool = True,
    lease: Optional[str] = None,
) -> Dict[str, Any]:
    if session.status not in ("active", "stepping"):
        raise ValueError(f"Session is {session.status}")
    lease = lease or getattr(session, "step_lease", None)
    if lease:
        require_step_lease(db, session, lease)

    spec = json.loads(session.spec_json)
    strategy = DSLStrategy(spec=spec)
    signals_df = strategy.generate_signals(df.copy())
    live_entry = live_exit = None
    risk = RiskConfig.from_spec(spec)
    meta = session.meta() if hasattr(session, "meta") else json.loads(session.meta_json or "{}")
    live = _execution_mode(meta) == "live"
    symbol = str(meta.get("symbol") or (spec.get("universe") or {}).get("symbols", ["RELIANCE"])[0])
    # Live warmup / bar completion still uses the session fetch interval.
    timeframe = str(meta.get("timeframe") or (spec.get("universe") or {}).get("timeframe") or "1d")
    if live:
        require_live_market(meta)
        require_kill_switch()
        require_live_fixed_sizing(spec)
        signals_df, live_entry, live_exit = _live_predicates(df, spec)
        # Live keeps PR #10 percent-equity sizing. Do not bind ATR cadence or stops.
        share_sizer, stop_distance_fn = None, None
        half_spread = 0.0
    else:
        # Sizing cadence must not treat a defaulted meta timeframe as a CSV request field.
        risk.bind_frame_cadence(
            df,
            meta=meta,
            spec=spec,
            request_timeframe=meta.get("explicit_timeframe"),
        )
        if "half_spread" in meta and meta.get("half_spread") is not None:
            half_spread = float(meta.get("half_spread") or 0.0)
        else:
            half_spread = float(risk.half_spread or 0.0)
        share_sizer, stop_distance_fn = risk.execution_hooks(df)

    engine = BacktestEngine(
        initial_capital=session.initial_capital,
        commission=session.commission,
        slippage=0.0 if live else session.slippage,
        position_size=risk.position_size,
        allow_short=risk.allow_short and not live,
        stop_loss_pct=risk.stop_loss_pct,
        take_profit_pct=risk.take_profit_pct,
        max_drawdown_pct=risk.max_drawdown_pct,
        share_sizer=share_sizer,
        stop_distance_fn=stop_distance_fn,
        half_spread=0.0 if live else half_spread,
    )

    engine.cash = session.cash
    engine.halted = bool(meta.get("halted"))
    engine.peak_equity = float(meta.get("peak_equity") or session.equity or session.initial_capital)
    pos = json.loads(session.position_json) if session.position_json else None
    if pos:
        engine.position = Position(
            entry_date=pd.to_datetime(pos["entry_date"]),
            entry_price=pos["entry_price"],
            shares=pos["shares"],
            side=pos["side"],
            stop_price=pos.get("stop_price"),
            take_price=pos.get("take_price"),
        )
    fills: List[dict] = json.loads(session.fills_json or "[]")
    equity_hist: List[dict] = json.loads(session.equity_json or "[]")
    broker_errors: List[dict] = []
    peak_equity = float(meta.get("peak_equity") or session.equity or session.initial_capital)
    halted = bool(meta.get("halted"))

    completed = completed_bar_count(signals_df, timeframe) if live else len(signals_df)
    last_acted = meta.get("last_acted_bar")
    live_idx: Optional[int] = None

    if live:
        get_broker(_broker_id(meta))
        if meta.get("pending_order"):
            try:
                pending_result = _reconcile_pending(meta)
            except StepLeaseLost:
                db.rollback()
                raise
            except BrokerError as e:
                if lease and not holds_step_lease(db, session, lease):
                    raise StepLeaseLost("Step lease lost; no writes applied") from e
                release_session_step(db, session, lease)
                raise BrokerError(sanitize_broker_message(str(e))) from e
            pending = meta.get("pending_order") or {}
            ref_idx = latest_completed_index(signals_df, timeframe)
            if ref_idx is None:
                ref_idx = min(max(session.bar_index, 0), len(signals_df) - 1)
            ref_row = signals_df.iloc[ref_idx]
            if pending_result:
                _settle_fill_delta(
                    engine,
                    pending,
                    pending_result,
                    date=ref_row["date"],
                    fills=fills,
                    close=float(ref_row["close"]),
                )
                meta["pending_order"] = pending
            still_open = (
                pending_result is None
                or (
                    not pending_result.is_terminal()
                    and not pending_result.is_filled()
                )
            )
            if still_open:
                _persist_step_outcome(
                    db,
                    session,
                    lease,
                    engine=engine,
                    fills=fills,
                    equity_hist=equity_hist,
                    meta=meta,
                    bar_index=session.bar_index,
                    status="active",
                    close=float(ref_row["close"]),
                    broker_errors=broker_errors,
                )
                out = session_to_dict(session, total_bars=len(signals_df))
                out["waiting_for_fill"] = True
                out["pending_order"] = {
                    "order_id": (pending_result.order_id if pending_result else pending.get("order_id")),
                    "status": (pending_result.status if pending_result else pending.get("status")),
                    "filled_quantity": (
                        pending_result.filled_quantity if pending_result else pending.get("filled_quantity")
                    ),
                }
                return out
            filled_now = int(pending_result.filled_quantity or 0) if pending_result else 0
            status_now = (pending_result.status or "").lower() if pending_result else ""
            meta["pending_order"] = None
            meta["last_order"] = {
                "order_id": pending_result.order_id if pending_result else pending.get("order_id"),
                "status": status_now,
                "filled_quantity": filled_now,
                "average_price": pending_result.average_price if pending_result else None,
                "tag": pending.get("tag"),
            }
            rejected = status_now == "rejected" or (status_now == "cancelled" and filled_now <= 0)
            if rejected:
                broker_errors.append(pending_result.to_dict() if pending_result else pending)
            # Settled pending order is this step's outcome. Do not submit another order
            # until the fill, position, and status are in one fenced write.
            _persist_step_outcome(
                db,
                session,
                lease,
                engine=engine,
                fills=fills,
                equity_hist=equity_hist,
                meta=meta,
                bar_index=max(session.bar_index, completed),
                status="stopped" if rejected else "active",
                close=float(ref_row["close"]),
                broker_errors=broker_errors,
            )
            out = session_to_dict(session, total_bars=len(signals_df))
            if broker_errors:
                out["broker_errors"] = broker_errors
            return out

        if session.status != "stopped":
            live_idx = latest_completed_index(signals_df, timeframe)
            if live_idx is None:
                _persist_step_outcome(
                    db,
                    session,
                    lease,
                    engine=engine,
                    fills=fills,
                    equity_hist=equity_hist,
                    meta=meta,
                    bar_index=session.bar_index,
                    status="active",
                    close=float(signals_df.iloc[-1]["close"]) if len(signals_df) else float(session.equity),
                )
                out = session_to_dict(session, total_bars=len(signals_df))
                out["waiting_for_bar"] = True
                return out
            cand_key = _bar_key(signals_df.iloc[live_idx]["date"])
            if (not _bar_after(cand_key, last_acted)) or (
                not live_bar_is_fresh(signals_df.iloc[live_idx]["date"], timeframe)
            ):
                _persist_step_outcome(
                    db,
                    session,
                    lease,
                    engine=engine,
                    fills=fills,
                    equity_hist=equity_hist,
                    meta=meta,
                    bar_index=session.bar_index,
                    status="active",
                    close=float(signals_df.iloc[live_idx]["close"]),
                )
                out = session_to_dict(session, total_bars=len(signals_df))
                out["waiting_for_bar"] = True
                return out
            start = live_idx
            end = live_idx + 1
            bars = 1
        else:
            start = 0
            end = 0
    else:
        start = session.bar_index
        end = min(len(signals_df), start + max(1, bars))
        if start >= len(signals_df):
            if exhaust_completes:
                values = {"status": "completed"}
                if lease:
                    values["step_lease"] = None
                commit_owned_session(db, session, lease, values)
            out = session_to_dict(session, total_bars=len(signals_df))
            out["waiting_for_bar"] = False if exhaust_completes else True
            return out

    for idx in range(start, end):
        if session.status == "stopped":
            break
        row = signals_df.iloc[idx]
        date = row["date"]
        close = float(row["close"])
        high = float(row["high"]) if "high" in row and pd.notna(row["high"]) else close
        low = float(row["low"]) if "low" in row and pd.notna(row["low"]) else close
        signal = int(row["signal"]) if "signal" in row and pd.notna(row["signal"]) else 0
        key = _bar_key(date)
        engine._bar_iloc = idx

        traded = None
        broker_fill: Optional[dict] = None
        intended_side = None
        intended_qty = 0

        if not live:
            pos_before = engine.position
            engine.apply_bar_risk(date, close)
            if pos_before is not None and engine.position is None:
                risk_action = "STOP" if pos_before.stop_price is not None else "RISK_EXIT"
                fills.append({
                    "date": str(date),
                    "equity": engine._calculate_equity(close),
                    "cash": engine.cash,
                    "close": close,
                    "signal": signal,
                    "bar_index": idx,
                    "action": risk_action,
                    "position": _serialize_position(engine.position),
                    "high": high,
                    "low": low,
                })
            if not engine.halted:
                if signal == 1:
                    if engine.position is None:
                        if engine._open_position(date, close, "LONG"):
                            traded = "BUY"
                    elif engine.position.side == "SHORT":
                        engine._close_position(date, close)
                        if engine._open_position(date, close, "LONG"):
                            traded = "COVER_BUY"
                        else:
                            traded = "COVER"
                elif signal == -1:
                    if engine.position is not None and engine.position.side == "LONG":
                        engine._close_position(date, close)
                        traded = "SELL"
                    elif engine.position is None and engine.allow_short:
                        if engine._open_position(date, close, "SHORT"):
                            traded = "SHORT"
            peak_equity = engine.peak_equity
            halted = engine.halted
        else:
            # Risk exits run in the stepper (engine.run is not used here).
            risk_reason, peak_equity = _risk_exit_reason(engine, risk, close, peak_equity)
            if risk_reason == "MAX_DD":
                halted = True
            if risk_reason and engine.position is not None:
                intended_side = "SELL" if engine.position.side == "LONG" else "BUY"
                intended_qty = int(round(float(engine.position.shares)))
                traded = risk_reason
            elif not halted:
                enter_now = bool(live_entry.iloc[idx]) if live_entry is not None else False
                leave_now = bool(live_exit.iloc[idx]) if live_exit is not None else False
                if engine.position is None and enter_now:
                    intended_side = "BUY"
                    intended_qty = quantity_from_notional(
                        cash=engine.cash,
                        price=close,
                        position_size=engine.position_size,
                        commission=engine.commission,
                    )
                    traded = "BUY"
                    signal = 1
                elif engine.position is not None and engine.position.side == "LONG" and leave_now:
                    intended_side = "SELL"
                    intended_qty = int(round(float(engine.position.shares)))
                    traded = "SELL"
                    signal = -1

        if live and traded and intended_side:
            if intended_qty <= 0:
                traded = None
            else:
                try:
                    result = _submit_live(
                        meta=meta,
                        symbol=symbol,
                        side=intended_side,
                        quantity=intended_qty,
                        session=session,
                        db=db,
                        bar_index=idx,
                        bar_key=key,
                        lease=lease,
                    )
                    last_acted = key
                    broker_fill = result.to_dict()
                    broker_fill["side"] = intended_side
                    broker_fill["requested_quantity"] = intended_qty
                    pending = meta.get("pending_order") or {}
                    status_now = (result.status or "").lower()
                    _settle_fill_delta(
                        engine,
                        pending,
                        result,
                        date=date,
                        fills=fills,
                        close=close,
                    )
                    meta["pending_order"] = pending
                    if status_now in ("rejected",) or (
                        status_now == "cancelled" and int(result.filled_quantity or 0) <= 0
                    ):
                        broker_errors.append({**broker_fill, "bar_index": idx, "date": str(date)})
                        fills.append(
                            {
                                "date": str(date),
                                "action": "BROKER_REJECT",
                                "close": close,
                                "equity": engine._calculate_equity(close),
                                "cash": engine.cash,
                                "signal": signal,
                                "bar_index": idx,
                                "broker": broker_fill,
                            }
                        )
                        traded = None
                        meta["pending_order"] = None
                        session.status = "stopped"
                        break
                    if result.is_terminal() or result.is_filled():
                        meta["pending_order"] = None
                        if status_now == "cancelled" and engine.position is not None:
                            traded = traded or pending.get("side")
                        close = float(result.average_price or close)
                    else:
                        fills.append(
                            {
                                "date": str(date),
                                "action": "BROKER_PENDING",
                                "close": close,
                                "equity": engine._calculate_equity(close),
                                "cash": engine.cash,
                                "signal": signal,
                                "bar_index": idx,
                                "broker": broker_fill,
                            }
                        )
                        traded = None
                        break
                except BrokerTimeoutError as e:
                    broker_errors.append(
                        {"error": sanitize_broker_message(str(e)), "bar_index": idx, "date": str(date)}
                    )
                    fills.append(
                        {
                            "date": str(date),
                            "action": "BROKER_UNCERTAIN",
                            "close": close,
                            "equity": engine._calculate_equity(close),
                            "cash": engine.cash,
                            "signal": signal,
                            "bar_index": idx,
                            "error": sanitize_broker_message(str(e)),
                        }
                    )
                    traded = None
                    last_acted = key
                    meta["last_acted_bar"] = key
                    break
                except StepLeaseLost:
                    db.rollback()
                    raise
                except BrokerError as e:
                    require_step_lease(db, session, lease)
                    broker_errors.append(
                        {
                            "error": sanitize_broker_message(str(e)),
                            "bar_index": idx,
                            "date": str(date),
                            "side": intended_side,
                        }
                    )
                    fills.append(
                        {
                            "date": str(date),
                            "action": "BROKER_ERROR",
                            "close": close,
                            "equity": engine._calculate_equity(close),
                            "cash": engine.cash,
                            "signal": signal,
                            "bar_index": idx,
                            "error": sanitize_broker_message(str(e)),
                        }
                    )
                    traded = None
                    session.status = "stopped"
                    break

        eq = engine._calculate_equity(close)
        peak_equity = max(peak_equity, eq)
        point = {
            "date": str(date),
            "equity": eq,
            "cash": engine.cash,
            "close": close,
            "signal": signal,
            "bar_index": idx,
            "execution_mode": "live" if live else "paper",
            "high": high,
            "low": low,
        }
        equity_hist.append(point)
        if traded:
            fill = {**point, "action": traded, "position": _serialize_position(engine.position)}
            if broker_fill:
                fill["broker"] = broker_fill
            fills.append(fill)
        if live:
            last_acted = key
            meta["last_acted_bar"] = key

    meta["peak_equity"] = peak_equity if live else engine.peak_equity
    meta["halted"] = halted if live else engine.halted

    next_bar_index = session.bar_index
    if not live:
        next_bar_index = end
    elif live_idx is not None:
        next_bar_index = max(session.bar_index, completed)

    mark_idx = live_idx if live and live_idx is not None else min(max(next_bar_index, 1), len(signals_df)) - 1
    last_close = float(signals_df.iloc[mark_idx]["close"])
    next_status = session.status

    if (not live) and next_bar_index >= len(signals_df) and exhaust_completes and next_status in (
        "active",
        "stepping",
    ):
        if engine.position is not None:
            last = signals_df.iloc[-1]
            engine._close_position(last["date"], float(last["close"]))
            fills.append(
                {
                    "date": str(last["date"]),
                    "action": "EOD_FLAT",
                    "equity": engine.cash,
                    "close": float(last["close"]),
                    "bar_index": next_bar_index - 1,
                }
            )
            last_close = float(last["close"])
        next_status = "completed"
    elif next_status == "stepping":
        next_status = "active"

    meta["peak_equity"] = peak_equity if live else engine.peak_equity
    meta["halted"] = halted if live else engine.halted
    _persist_step_outcome(
        db,
        session,
        lease,
        engine=engine,
        fills=fills,
        equity_hist=equity_hist,
        meta=meta,
        bar_index=next_bar_index,
        status=next_status,
        close=last_close,
        broker_errors=broker_errors,
    )
    db.refresh(session)
    out = session_to_dict(session, total_bars=len(signals_df))
    if broker_errors:
        out["broker_errors"] = broker_errors
    if live and session.status == "active":
        latest = latest_completed_index(signals_df, timeframe)
        watermark = (session.meta() if hasattr(session, "meta") else {}).get("last_acted_bar")
        if latest is None or not _bar_after(_bar_key(signals_df.iloc[latest]["date"]), watermark):
            out["waiting_for_bar"] = True
        elif not live_bar_is_fresh(signals_df.iloc[latest]["date"], timeframe):
            out["waiting_for_bar"] = True
    elif not exhaust_completes and session.bar_index >= len(signals_df) and session.status == "active":
        out["waiting_for_bar"] = True
    return out


def session_to_dict(session: PaperSession, total_bars: Optional[int] = None) -> Dict[str, Any]:
    meta = session.meta() if hasattr(session, "meta") else json.loads(session.meta_json or "{}")
    public_meta = dict(meta)
    public_meta.pop("pending_order", None)
    pending = meta.get("pending_order")
    return {
        "id": session.id,
        "strategy_name": session.strategy_name,
        "strategy_id": session.strategy_id,
        "status": session.status,
        "execution_mode": _execution_mode(meta),
        "broker": meta.get("broker") or meta.get("resolved_broker"),
        "initial_capital": session.initial_capital,
        "cash": session.cash,
        "equity": session.equity,
        "return_pct": ((session.equity - session.initial_capital) / session.initial_capital) * 100,
        "bar_index": session.bar_index,
        "total_bars": total_bars,
        "position": json.loads(session.position_json or "null"),
        "fills": json.loads(session.fills_json or "[]")[-50:],
        "equity_curve": json.loads(session.equity_json or "[]")[-200:],
        "market_data": public_meta,
        "pending_order": (
            {
                "order_id": pending.get("order_id"),
                "status": pending.get("status"),
                "side": pending.get("side"),
            }
            if pending
            else None
        ),
        "broker_errors": list(meta.get("last_broker_errors") or []),
        "created_at": session.created_at.isoformat() if session.created_at else None,
    }
