"""Paper / live trading sessions — same DSL path; live places broker orders when opted in."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import pandas as pd
from sqlalchemy.orm import Session

from ..backtest_engine import BacktestEngine, Position
from .broker.base import BrokerError, OrderResult
from .broker.factory import get_broker
from .broker.service import place_market_order, quantity_from_notional
from .db import PaperSession
from .dsl_strategy import DSLStrategy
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
    session = PaperSession(
        user_id=user_id,
        strategy_id=strategy_id,
        strategy_name=strategy.name,
        spec_json=json.dumps(spec),
        status="active",
        initial_capital=initial_capital,
        cash=initial_capital,
        equity=initial_capital,
        bar_index=0,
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


def _place_live_order(
    *,
    meta: Dict[str, Any],
    symbol: str,
    side: str,
    quantity: int,
    session_id: int,
    bar_index: int,
) -> OrderResult:
    if quantity <= 0:
        raise BrokerError(f"Refusing live order with non-positive quantity ({quantity})")
    product = str(meta.get("broker_product") or "CNC")
    tag = f"s{session_id}b{bar_index}"[:20]
    return place_market_order(
        symbol=symbol,
        side=side,
        quantity=quantity,
        broker=_broker_id(meta),
        product=product,
        tag=tag,
    )


def step_paper_session(
    db: Session,
    session: PaperSession,
    df: pd.DataFrame,
    bars: int = 1,
    *,
    exhaust_completes: bool = True,
) -> Dict[str, Any]:
    if session.status != "active":
        raise ValueError(f"Session is {session.status}")

    spec = json.loads(session.spec_json)
    strategy = DSLStrategy(spec=spec)
    signals_df = strategy.generate_signals(df.copy())
    risk = RiskConfig.from_spec(spec)
    meta = session.meta() if hasattr(session, "meta") else json.loads(session.meta_json or "{}")
    live = _execution_mode(meta) == "live"
    symbol = str(meta.get("symbol") or (spec.get("universe") or {}).get("symbols", ["RELIANCE"])[0])

    engine = BacktestEngine(
        initial_capital=session.initial_capital,
        commission=session.commission,
        slippage=0.0 if live else session.slippage,
        position_size=risk.position_size,
        allow_short=risk.allow_short and not live,  # live cash equities: long-only for safety
        stop_loss_pct=risk.stop_loss_pct,
        take_profit_pct=risk.take_profit_pct,
        max_drawdown_pct=risk.max_drawdown_pct,
    )

    # Restore engine state from session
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

    start = session.bar_index
    end = min(len(signals_df), start + max(1, bars))
    if start >= len(signals_df):
        if exhaust_completes:
            session.status = "completed"
            db.commit()
        out = session_to_dict(session, total_bars=len(signals_df))
        out["waiting_for_bar"] = not exhaust_completes
        return out

    # Warm broker adapter once per step batch when live.
    if live:
        get_broker(_broker_id(meta))

    for idx in range(start, end):
        row = signals_df.iloc[idx]
        date = row["date"]
        close = float(row["close"])
        signal = int(row["signal"])

        traded = None
        broker_fill: Optional[dict] = None

        intended_side = None
        intended_qty = 0
        if signal == 1:
            if engine.position is None:
                intended_side = "BUY"
                if live:
                    intended_qty = quantity_from_notional(
                        cash=engine.cash,
                        price=close,
                        position_size=engine.position_size,
                        commission=engine.commission,
                    )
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

        if live and traded in ("BUY", "SELL", "COVER_BUY") and intended_side:
            if intended_qty <= 0 and traded == "BUY":
                # Cannot afford a whole share — skip without error.
                traded = None
            else:
                try:
                    result = _place_live_order(
                        meta=meta,
                        symbol=symbol,
                        side=intended_side,
                        quantity=max(1, intended_qty),
                        session_id=session.id,
                        bar_index=idx,
                    )
                    broker_fill = {
                        "broker": result.broker,
                        "order_id": result.order_id,
                        "status": result.status,
                        "message": result.message,
                        "quantity": max(1, intended_qty),
                        "side": intended_side,
                    }
                    if not result.success:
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
                        # Stop advancing further bars on reject for safety.
                        end = idx + 1
                        session.status = "stopped"
                        break
                except BrokerError as e:
                    broker_errors.append(
                        {"error": str(e), "bar_index": idx, "date": str(date), "side": intended_side}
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
                            "error": str(e),
                        }
                    )
                    traded = None
                    end = idx + 1
                    session.status = "stopped"
                    break

        if traded == "BUY":
            if live and intended_qty > 0:
                # Apply whole-share fill at bar close (market order approximation).
                entry_price = close
                commission_cost = intended_qty * entry_price * engine.commission
                engine.cash -= intended_qty * entry_price + commission_cost
                engine.position = Position(
                    entry_date=date,
                    entry_price=entry_price,
                    shares=float(intended_qty),
                    side="LONG",
                )
            else:
                engine._open_position(date, close, "LONG")
        elif traded == "COVER_BUY":
            engine._close_position(date, close)
            engine._open_position(date, close, "LONG")
        elif traded == "SELL":
            if live and engine.position is not None:
                exit_price = close
                proceeds = engine.position.shares * exit_price
                commission_cost = proceeds * engine.commission
                engine.cash += proceeds - commission_cost
                engine.position = None
            else:
                engine._close_position(date, close)
        elif traded == "SHORT":
            engine._open_position(date, close, "SHORT")

        eq = engine._calculate_equity(close)
        point = {
            "date": str(date),
            "equity": eq,
            "cash": engine.cash,
            "close": close,
            "signal": signal,
            "bar_index": idx,
            "execution_mode": "live" if live else "paper",
        }
        equity_hist.append(point)
        if traded:
            fill = {**point, "action": traded, "position": _serialize_position(engine.position)}
            if broker_fill:
                fill["broker"] = broker_fill
            fills.append(fill)

    if end > start:
        session.bar_index = end
        session.cash = engine.cash
        last_close = float(signals_df.iloc[min(end, len(signals_df)) - 1]["close"])
        session.equity = engine._calculate_equity(last_close)
        session.position_json = json.dumps(_serialize_position(engine.position))
        session.fills_json = json.dumps(fills)
        session.equity_json = json.dumps(equity_hist[-500:])  # cap storage
        if broker_errors:
            meta = dict(meta)
            meta["last_broker_errors"] = broker_errors[-5:]
            session.meta_json = json.dumps(meta)

    if end >= len(signals_df) and exhaust_completes and session.status == "active":
        # Flatten remaining position at end (paper only — never auto-flatten live at EOD)
        if engine.position is not None and not live:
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
                        "bar_index": end - 1,
                    }
                ]
            )
        if not live:
            session.status = "completed"
    db.commit()
    db.refresh(session)
    out = session_to_dict(session, total_bars=len(signals_df))
    if broker_errors:
        out["broker_errors"] = broker_errors
    if not exhaust_completes and session.bar_index >= len(signals_df) and session.status == "active":
        out["waiting_for_bar"] = True
    return out


def session_to_dict(session: PaperSession, total_bars: Optional[int] = None) -> Dict[str, Any]:
    meta = session.meta() if hasattr(session, "meta") else json.loads(session.meta_json or "{}")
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
        "market_data": meta,
        "created_at": session.created_at.isoformat() if session.created_at else None,
    }
