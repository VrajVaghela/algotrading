"""Paper / live trading sessions — same DSL path; live places broker orders when opted in."""

from __future__ import annotations

import json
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


def _serialize_position(pos: Optional[Position]) -> Optional[dict]:
    if pos is None:
        return None
    return {
        "entry_date": str(pos.entry_date),
        "entry_price": pos.entry_price,
        "shares": pos.shares,
        "side": pos.side,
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


def _bar_key(value: Any) -> str:
    ts = pd.to_datetime(value)
    if getattr(ts, "tzinfo", None) is not None:
        ts = ts.tz_convert("Asia/Kolkata")
    return str(ts)


def completed_bar_count(df: pd.DataFrame, timeframe: str = "1d") -> int:
    """Drop a still-forming last bar. Historical/daily bars dated before today are complete."""
    if df is None or len(df) == 0:
        return 0
    tf = (timeframe or "1d").lower()
    last = pd.to_datetime(df.iloc[-1]["date"])
    now = pd.Timestamp.now(tz="Asia/Kolkata")
    if last.tzinfo is None:
        last_ist = last.tz_localize("Asia/Kolkata")
    else:
        last_ist = last.tz_convert("Asia/Kolkata")
    if tf in ("1d", "day", "1w", "1wk", "week"):
        if last_ist.date() >= now.date():
            return max(0, len(df) - 1)
        return len(df)
    # Intraday: treat the newest bar as forming.
    return max(0, len(df) - 1)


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
    market_meta: Optional[Dict[str, Any]] = None,
) -> PaperSession:
    strategy = DSLStrategy(spec=spec)
    meta = dict(market_meta or {})
    meta.setdefault("bars_at_start", len(df))
    meta.setdefault("execution_mode", "paper")
    bar_index = 0
    if _execution_mode(meta) == "live":
        require_live_market(meta)
        timeframe = str(meta.get("timeframe") or (spec.get("universe") or {}).get("timeframe") or "1d")
        # Warm up on historical lookback; do not trade those bars.
        bar_index = completed_bar_count(df, timeframe)
        meta["warmup_bars"] = bar_index
        meta["peak_equity"] = initial_capital
        meta["halted"] = False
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


def claim_session_for_step(db: Session, session_id: int, user_id: int) -> Optional[PaperSession]:
    """Serialize steps: only one in-flight step per session."""
    claimed = (
        db.query(PaperSession)
        .filter_by(id=session_id, user_id=user_id, status="active")
        .update({"status": "stepping"}, synchronize_session=False)
    )
    db.commit()
    if not claimed:
        return None
    return db.query(PaperSession).filter_by(id=session_id, user_id=user_id).first()


def release_session_step(db: Session, session: PaperSession) -> None:
    if session.status == "stepping":
        session.status = "active"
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
    if risk.stop_loss_pct is not None and adverse >= risk.stop_loss_pct:
        return "STOP_LOSS", peak
    if risk.take_profit_pct is not None and favorable >= risk.take_profit_pct:
        return "TAKE_PROFIT", peak
    return None, peak


def _reconcile_pending(meta: Dict[str, Any]) -> Optional[OrderResult]:
    pending = meta.get("pending_order") or None
    if not pending:
        return None
    return reconcile_order(
        broker=_broker_id(meta),
        order_id=pending.get("order_id"),
        tag=pending.get("tag"),
    )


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
) -> OrderResult:
    if quantity <= 0:
        raise BrokerError(f"Refusing live order with non-positive quantity ({quantity})")
    require_kill_switch()
    product = str(meta.get("broker_product") or "CNC")
    tag = f"s{session.id}b{bar_index}"[:20]
    intent = {
        "tag": tag,
        "side": side,
        "quantity": quantity,
        "bar_index": bar_index,
        "bar_key": bar_key,
        "status": "submitting",
        "order_id": None,
    }
    meta["pending_order"] = intent
    _persist_meta(session, meta)
    db.commit()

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
        intent["status"] = "uncertain"
        meta["pending_order"] = intent
        _persist_meta(session, meta)
        db.commit()
        raise
    except BrokerError:
        intent["status"] = "error"
        meta["pending_order"] = intent
        _persist_meta(session, meta)
        db.commit()
        raise

    intent["order_id"] = result.order_id
    intent["status"] = result.status or "open"
    if result.is_filled() or result.is_terminal():
        meta["pending_order"] = None
        meta["last_order"] = {
            "order_id": result.order_id,
            "status": result.status,
            "filled_quantity": result.filled_quantity,
            "average_price": result.average_price,
            "tag": tag,
        }
    else:
        meta["pending_order"] = intent
    _persist_meta(session, meta)
    db.commit()
    return result


def step_paper_session(
    db: Session,
    session: PaperSession,
    df: pd.DataFrame,
    bars: int = 1,
    *,
    exhaust_completes: bool = True,
) -> Dict[str, Any]:
    if session.status not in ("active", "stepping"):
        raise ValueError(f"Session is {session.status}")

    spec = json.loads(session.spec_json)
    strategy = DSLStrategy(spec=spec)
    signals_df = strategy.generate_signals(df.copy())
    live_entry = live_exit = None
    risk = RiskConfig.from_spec(spec)
    meta = session.meta() if hasattr(session, "meta") else json.loads(session.meta_json or "{}")
    live = _execution_mode(meta) == "live"
    symbol = str(meta.get("symbol") or (spec.get("universe") or {}).get("symbols", ["RELIANCE"])[0])
    timeframe = str(meta.get("timeframe") or (spec.get("universe") or {}).get("timeframe") or "1d")

    if live:
        require_live_market(meta)
        require_kill_switch()
        signals_df, live_entry, live_exit = _live_predicates(df, spec)

    engine = BacktestEngine(
        initial_capital=session.initial_capital,
        commission=session.commission,
        slippage=0.0 if live else session.slippage,
        position_size=risk.position_size,
        allow_short=risk.allow_short and not live,
        stop_loss_pct=risk.stop_loss_pct,
        take_profit_pct=risk.take_profit_pct,
        max_drawdown_pct=risk.max_drawdown_pct,
    )

    engine.cash = session.cash
    pos = json.loads(session.position_json) if session.position_json else None
    if pos:
        engine.position = Position(
            entry_date=pd.to_datetime(pos["entry_date"]),
            entry_price=pos["entry_price"],
            shares=pos["shares"],
            side=pos["side"],
        )
    fills: List[dict] = json.loads(session.fills_json or "[]")
    equity_hist: List[dict] = json.loads(session.equity_json or "[]")
    broker_errors: List[dict] = []
    peak_equity = float(meta.get("peak_equity") or session.equity or session.initial_capital)
    halted = bool(meta.get("halted"))

    completed = completed_bar_count(signals_df, timeframe) if live else len(signals_df)
    start = session.bar_index
    if live:
        # Only newly completed bars; never replay historical lookback.
        end = min(completed, start + 1)
        bars = 1
    else:
        end = min(len(signals_df), start + max(1, bars))

    if start >= (completed if live else len(signals_df)):
        if exhaust_completes and not live:
            session.status = "completed"
            db.commit()
        elif session.status == "stepping":
            session.status = "active"
            db.commit()
        out = session_to_dict(session, total_bars=len(signals_df))
        out["waiting_for_bar"] = True if live or not exhaust_completes else False
        return out

    if live:
        get_broker(_broker_id(meta))
        if meta.get("pending_order"):
            try:
                pending_result = _reconcile_pending(meta)
            except BrokerError as e:
                if session.status == "stepping":
                    session.status = "active"
                db.commit()
                raise BrokerError(sanitize_broker_message(str(e))) from e
            if pending_result and not pending_result.is_terminal() and not pending_result.is_filled():
                if session.status == "stepping":
                    session.status = "active"
                db.commit()
                out = session_to_dict(session, total_bars=len(signals_df))
                out["waiting_for_fill"] = True
                out["pending_order"] = {
                    "order_id": pending_result.order_id,
                    "status": pending_result.status,
                    "filled_quantity": pending_result.filled_quantity,
                }
                return out
            if pending_result and pending_result.is_filled():
                pending = meta.get("pending_order") or {}
                fill_px = float(pending_result.average_price or 0) or float(
                    signals_df.iloc[min(start, len(signals_df) - 1)]["close"]
                )
                _apply_live_fill(
                    engine,
                    date=signals_df.iloc[min(start, len(signals_df) - 1)]["date"],
                    side=str(pending.get("side") or "BUY"),
                    quantity=int(pending_result.filled_quantity or 0),
                    price=fill_px,
                )
                fills.append(
                    {
                        "date": str(signals_df.iloc[min(start, len(signals_df) - 1)]["date"]),
                        "action": pending.get("side"),
                        "close": fill_px,
                        "equity": engine._calculate_equity(fill_px),
                        "cash": engine.cash,
                        "bar_index": pending.get("bar_index"),
                        "broker": pending_result.to_dict(),
                    }
                )
                meta["pending_order"] = None
            elif pending_result and pending_result.status in ("rejected", "cancelled"):
                broker_errors.append(pending_result.to_dict())
                meta["pending_order"] = None
                session.status = "stopped"

    last_acted = meta.get("last_acted_bar")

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

        if live and last_acted and key <= str(last_acted):
            continue

        traded = None
        broker_fill: Optional[dict] = None
        intended_side = None
        intended_qty = 0

        # Risk exits run in the stepper (engine.run is not used here).
        risk_reason, peak_equity = _risk_exit_reason(engine, risk, close, peak_equity)
        if risk_reason and engine.position is not None:
            intended_side = "SELL" if engine.position.side == "LONG" else "BUY"
            intended_qty = int(round(float(engine.position.shares)))
            traded = risk_reason
            if risk_reason == "MAX_DD":
                halted = True
        elif not halted:
            if live:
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
            elif signal == 1:
                if engine.position is None:
                    intended_side = "BUY"
                    traded = "BUY"
                elif engine.position.side == "SHORT":
                    intended_side = "BUY"
                    intended_qty = int(round(float(engine.position.shares)))
                    traded = "COVER_BUY"
            elif signal == -1:
                if engine.position is not None and engine.position.side == "LONG":
                    intended_side = "SELL"
                    intended_qty = int(round(float(engine.position.shares)))
                    traded = "SELL"
                elif engine.position is None and engine.allow_short:
                    traded = "SHORT"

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
                    )
                    broker_fill = result.to_dict()
                    broker_fill["side"] = intended_side
                    broker_fill["requested_quantity"] = intended_qty
                    if not result.success or result.status in ("rejected", "cancelled"):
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
                        session.status = "stopped"
                        break
                    filled_qty = int(result.filled_quantity or 0)
                    if filled_qty <= 0 or not (result.is_filled() or result.status == "partial"):
                        # Ack / open / unknown — do not invent a fill at candle close.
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
                        session.bar_index = idx  # retry this bar after reconcile
                        break
                    fill_px = float(result.average_price or close)
                    _apply_live_fill(
                        engine,
                        date=date,
                        side=intended_side,
                        quantity=filled_qty,
                        price=fill_px,
                    )
                    close = fill_px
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
                    session.bar_index = idx
                    break
                except BrokerError as e:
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

        if not live:
            if traded == "BUY":
                engine._open_position(date, close, "LONG")
            elif traded == "COVER_BUY":
                engine._close_position(date, close)
                engine._open_position(date, close, "LONG")
            elif traded in ("SELL", "STOP_LOSS", "TAKE_PROFIT", "MAX_DD"):
                engine._close_position(date, close)
            elif traded == "SHORT":
                engine._open_position(date, close, "SHORT")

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

    if live:
        meta["peak_equity"] = peak_equity
        meta["halted"] = halted
        session.meta_json = json.dumps(meta)

    advanced = session.bar_index if live and session.bar_index == start and fills and fills[-1].get("action") in (
        "BROKER_PENDING",
        "BROKER_UNCERTAIN",
    ) else end
    if not (live and session.bar_index == start and any(
        f.get("action") in ("BROKER_PENDING", "BROKER_UNCERTAIN") for f in fills[-2:]
    )):
        if end > start or (live and last_acted):
            session.bar_index = end if not live else max(session.bar_index, end)

    session.cash = engine.cash
    last_close = float(signals_df.iloc[min(max(session.bar_index, 1), len(signals_df)) - 1]["close"])
    session.equity = engine._calculate_equity(last_close)
    session.position_json = json.dumps(_serialize_position(engine.position))
    session.fills_json = json.dumps(fills)
    session.equity_json = json.dumps(equity_hist[-500:])
    if broker_errors:
        meta = dict(session.meta())
        meta["last_broker_errors"] = broker_errors[-5:]
        session.meta_json = json.dumps(meta)

    if (not live) and session.bar_index >= len(signals_df) and exhaust_completes and session.status in (
        "active",
        "stepping",
    ):
        if engine.position is not None:
            last = signals_df.iloc[-1]
            engine._close_position(last["date"], float(last["close"]))
            session.cash = engine.cash
            session.equity = engine.cash
            session.position_json = "null"
            session.fills_json = json.dumps(
                fills
                + [
                    {
                        "date": str(last["date"]),
                        "action": "EOD_FLAT",
                        "equity": engine.cash,
                        "close": float(last["close"]),
                        "bar_index": session.bar_index - 1,
                    }
                ]
            )
        session.status = "completed"
    elif session.status == "stepping":
        session.status = "active"

    db.commit()
    db.refresh(session)
    out = session_to_dict(session, total_bars=len(signals_df))
    if broker_errors:
        out["broker_errors"] = broker_errors
    if live and session.status == "active" and session.bar_index >= completed:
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
        "created_at": session.created_at.isoformat() if session.created_at else None,
    }
