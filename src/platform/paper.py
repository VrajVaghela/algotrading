"""Paper trading sessions — replay bars as simulated live market."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import pandas as pd
from sqlalchemy.orm import Session

from ..backtest_engine import BacktestEngine, Position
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
        "stop_price": pos.stop_price,
        "take_price": pos.take_price,
    }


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
    # None → use Spec; explicit request value wins (including 0).
    if half_spread is None:
        meta["half_spread"] = float(RiskConfig.from_spec(spec).half_spread or 0.0)
    else:
        meta["half_spread"] = float(half_spread)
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


def _session_meta(session: PaperSession) -> dict:
    if hasattr(session, "meta"):
        return dict(session.meta() or {})
    try:
        return json.loads(session.meta_json or "{}")
    except json.JSONDecodeError:
        return {}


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
    meta = _session_meta(session)
    risk = RiskConfig.from_spec(spec)
    risk.bind_frame_cadence(df, meta=meta, spec=spec, request_timeframe=meta.get("timeframe"))
    if "half_spread" in meta and meta.get("half_spread") is not None:
        half_spread = float(meta.get("half_spread") or 0.0)
    else:
        half_spread = float(risk.half_spread or 0.0)
    share_sizer, stop_distance_fn = risk.execution_hooks(df)

    engine = BacktestEngine(
        initial_capital=session.initial_capital,
        commission=session.commission,
        slippage=session.slippage,
        position_size=risk.position_size,
        allow_short=risk.allow_short,
        stop_loss_pct=risk.stop_loss_pct,
        take_profit_pct=risk.take_profit_pct,
        max_drawdown_pct=risk.max_drawdown_pct,
        share_sizer=share_sizer,
        stop_distance_fn=stop_distance_fn,
        half_spread=half_spread,
    )

    engine.cash = session.cash
    engine.halted = bool(meta.get("halted", False))
    engine.peak_equity = float(meta.get("peak_equity", session.initial_capital))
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

    start = session.bar_index
    end = min(len(signals_df), start + max(1, bars))
    if start >= len(signals_df):
        if exhaust_completes:
            session.status = "completed"
            db.commit()
        out = session_to_dict(session, total_bars=len(signals_df))
        out["waiting_for_bar"] = not exhaust_completes
        return out

    for idx in range(start, end):
        engine._bar_iloc = idx
        row = signals_df.iloc[idx]
        date = row["date"]
        close = float(row["close"])
        signal = int(row["signal"])

        pos_before = engine.position
        engine.apply_bar_risk(date, close)
        risk_exit = pos_before is not None and engine.position is None

        traded = None
        if risk_exit:
            traded = "STOP" if pos_before.stop_price is not None else "RISK_EXIT"
            # Record the risk fill before any same-bar re-entry overwrites `traded`.
            eq_after_risk = engine._calculate_equity(close)
            fills.append({
                "date": str(date),
                "equity": eq_after_risk,
                "cash": engine.cash,
                "close": close,
                "signal": signal,
                "bar_index": idx,
                "action": traded,
                "position": _serialize_position(engine.position),
            })
            traded = None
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

        eq = engine._calculate_equity(close)
        point = {
            "date": str(date),
            "equity": eq,
            "cash": engine.cash,
            "close": close,
            "signal": signal,
            "bar_index": idx,
        }
        equity_hist.append(point)
        if traded:
            fills.append({**point, "action": traded, "position": _serialize_position(engine.position)})

    if end > start:
        session.bar_index = end
        session.cash = engine.cash
        session.equity = engine._calculate_equity(float(signals_df.iloc[end - 1]["close"]))
        session.position_json = json.dumps(_serialize_position(engine.position))
        session.fills_json = json.dumps(fills)
        session.equity_json = json.dumps(equity_hist[-500:])  # cap storage
        meta["halted"] = engine.halted
        meta["peak_equity"] = engine.peak_equity
        session.meta_json = json.dumps(meta)
    if end >= len(signals_df) and exhaust_completes:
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
                        "bar_index": end - 1,
                    }
                ]
            )
        session.status = "completed"
    db.commit()
    db.refresh(session)
    out = session_to_dict(session, total_bars=len(signals_df))
    if not exhaust_completes and session.bar_index >= len(signals_df):
        out["waiting_for_bar"] = True
    return out


def session_to_dict(session: PaperSession, total_bars: Optional[int] = None) -> Dict[str, Any]:
    meta = session.meta() if hasattr(session, "meta") else json.loads(session.meta_json or "{}")
    return {
        "id": session.id,
        "strategy_name": session.strategy_name,
        "strategy_id": session.strategy_id,
        "status": session.status,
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
