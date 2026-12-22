"""Paper / live trading sessions — same DSL path; live places broker orders when opted in."""

from __future__ import annotations

import json
import math
import os
import secrets
from datetime import datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
from requests import RequestException
from sqlalchemy.orm import Session

from ..backtest_engine import BacktestEngine, Position
from .limits import MAX_PANEL_BARS
from .broker.base import BrokerError, BrokerTimeoutError, OrderResult, sanitize_broker_message
from .broker.factory import credentials_present, get_broker, require_live_allowed
from .broker.service import quantity_from_notional, reconcile_order, submit_and_reconcile
from .data.quality import bar_tradable, last_tradable_row
from .db import PaperSession, User, require_session_storage
from .dsl import LEGACY_WARNING, fill_timing
from .analytics.costs_india import IndiaLedger, WARNING as FEE_WARNING
from .dsl_strategy import DSLStrategy, _compute_indicators, predicate_values
from .marketdata.symbols import is_index, split_exchange_symbol
from .portfolio_risk import policies
from .portfolio_risk.limits import Gate
from .ops import audit, reconcile
from .risk import RiskConfig
from .sizing import normalize_timeframe, resolve_cadence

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
        "stop_distance": pos.entry_price - pos.stop_price if pos.stop_price is not None else None,
        "take_price": pos.take_price,
    }


def _execution_mode(meta: Dict[str, Any]) -> str:
    mode = str(meta.get("execution_mode") or "paper").strip().lower()
    if mode not in ("live", "paper"):
        raise ValueError("Unknown execution mode")
    if mode != "live" and (meta.get("pending_order") or meta.get("authorized_user_id")):
        raise ValueError("Missing live session binding; reconciliation required")
    return mode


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
    if resolve_cadence(None, tf) != "intraday" or tf == "intraday":
        return False
    duration = tf[:-1] + "min" if tf.endswith("m") else tf
    return now >= bar + pd.Timedelta(duration)


def completed_bar_count(df: pd.DataFrame, timeframe: str = "1d") -> int:
    """Count candles whose interval has actually closed. Drop still-forming tail bars."""
    if df is None or len(df) == 0:
        return 0
    tf = normalize_timeframe(timeframe) or "1d"
    now = pd.Timestamp.now(tz="Asia/Kolkata")
    n = len(df)
    while n > 0 and not bar_is_complete(df.iloc[n - 1]["date"], tf, now=now):
        n -= 1
    return n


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


def _live_predicates(row, spec, position):
    """Use only the confirmed broker position and the completed bar."""
    values = predicate_values(spec, row, position)
    return values["BUY"], values["SELL"]


def fixed_decision(engine, row, spec, risk_reason, halted):
    """Pure long-CNC decision, shared with the after-close planner."""
    if risk_reason and engine.position is not None:
        return risk_reason, "SELL", int(round(float(engine.position.shares)))
    if not halted:
        enter, leave = _live_predicates(row, spec, engine.position)
        if engine.position is None and enter:
            return "BUY", "BUY", quantity_from_notional(
                cash=engine.cash, price=float(row["close"]), position_size=engine.position_size,
                commission=engine.commission,
            )
        if engine.position is not None and engine.position.side == "LONG" and leave:
            return "SELL", "SELL", int(round(float(engine.position.shares)))
    return None, None, 0


def live_dynamic_enabled() -> bool:
    """Separate default-off switch for live vol-target, stop-risk and single-name v2."""
    return str(os.environ.get("BROKER_LIVE_DYNAMIC") or "").strip().lower() in ("1", "true", "yes", "on")


def live_cash_fraction(risk: RiskConfig) -> float:
    """Authorized cash fraction for a live BUY. Never above 1, never raised by leverage."""
    if risk.forecast or risk.sizing_mode != "percent_equity":
        return max(0.0, min(1.0, float(risk.max_leverage)))
    return max(0.0, min(1.0, float(risk.position_size)))


def cap_live_buy_quantity(*, requested: int, cash: float, price: float, commission: float,
                          risk: RiskConfig, approved: Optional[int] = None) -> int:
    """Shrink a live BUY to cash, fees and any tighter approved quantity. Never round up."""
    requested = max(0, int(requested))
    affordable = quantity_from_notional(
        cash=cash, price=price, position_size=live_cash_fraction(risk), commission=commission,
    )
    capped = min(requested, affordable)
    if approved is not None:
        capped = min(capped, max(0, int(approved)))
    return max(0, capped)


def require_live_fixed_sizing(spec: Dict[str, Any], meta: Optional[dict] = None) -> None:
    """Live broker orders keep PR #10 percent-equity sizing and the cash cap."""
    require_live_sizing(spec, meta, dynamic=False)


def require_live_sizing(spec: Dict[str, Any], meta: Optional[dict] = None, *,
                        dynamic: Optional[bool] = None) -> None:
    """Authorize a live spec. Dynamic modes stay off unless BROKER_LIVE_DYNAMIC is set."""
    meta = meta or {}
    enabled = live_dynamic_enabled() if dynamic is None else bool(dynamic)
    execution = spec.get("execution") or {}
    if not isinstance(execution, dict):
        raise ValueError("Live execution must be an object.")
    if execution.get("cost_preset") is not None:
        raise ValueError("India fee scenarios are simulation-only.")
    forecast = "forecast" in spec
    version = spec.get("version", 2 if forecast else 1)
    if not enabled:
        if version != 1 or forecast:
            raise ValueError("Live execution requires a v1 strategy.")
    elif forecast:
        if version != 2 or len((spec.get("universe") or {}).get("symbols", [])) != 1:
            raise ValueError("Live v2 execution supports a single-name forecast only.")
    elif version != 1:
        raise ValueError("Live execution requires a v1 strategy.")
    risk = RiskConfig.from_spec(spec)
    if (risk.allow_short or (spec.get("entry") or {}).get("short") or (spec.get("exit") or {}).get("short")
            or len((spec.get("universe") or {}).get("symbols", [])) > 1
            or any(str(product).upper() != "CNC" for product in (
                meta.get("broker_product", "CNC"), meta.get("product", "CNC"), execution.get("product", "CNC"),
                spec.get("product", "CNC")))):
        raise ValueError("Live execution supports single-symbol long-only CNC only.")
    allowed_fills = (None, "same_close", "next_open")
    if execution.get("fill") not in allowed_fills or execution.get("capital_mode") not in (None, "compounding"):
        raise ValueError("Unsupported live fill or capital mode.")
    atr_stop = any(
        any(block.get(key) is not None for key in ("atr_stop", "atr_stop_mult", "atr_stop_multiplier"))
        or "atr" in str(block.get("stop_type", "")).lower()
        for block in (spec, spec.get("constraints") or {}, spec.get("sizing") or {}, execution,
                      meta, meta.get("risk") or {})
    )
    allowed_modes = {"percent_equity", "volatility_target", "risk_percent"} if enabled else {"percent_equity"}
    if (risk.sizing_mode not in allowed_modes or (atr_stop and not enabled)
            or not math.isfinite(risk.sizing_value)
            or not math.isfinite(risk.max_leverage) or risk.sizing_value < 0):
        raise ValueError(
            "Live broker execution supports percent_equity sizing only. "
            "Volatility-target, risk-percent, fixed-share sizing, and ATR stops "
            "are not available in live mode."
            if not enabled else
            "Live dynamic execution supports percent_equity, volatility_target, "
            "risk_percent and single-name v2 only."
        )
    if enabled and (forecast or risk.sizing_mode in ("volatility_target", "risk_percent")
                    or risk.stop_loss_pct):
        risk.bind_frame_cadence(pd.DataFrame(), meta=meta, spec=spec,
                                request_timeframe=meta.get("explicit_timeframe"))
        if forecast and risk.timeframe not in (None, "1d"):
            raise ValueError("Forecast replay requires daily history")


def freeze_live_stop(risk: RiskConfig, df: pd.DataFrame, idx: int, price: float) -> Dict[str, Any]:
    """Capture the decision-time stop distance. Never recompute this at settlement."""
    stop_fn = risk.stop_distance_fn(df)
    distance = None if stop_fn is None else stop_fn(price, idx)
    terms = {
        "stop_distance": None if distance is None else float(distance),
        "atr_stop_mult": float(risk.atr_stop_mult),
        "atr_period": int(risk.atr_period),
        "decision_price": float(price),
        "decision_bar": int(idx),
    }
    if distance is not None and (not math.isfinite(distance) or distance <= 0):
        raise BrokerError("Missing or stale stop distance; reconciliation required")
    if distance and not risk.stop_loss_pct and risk.sizing_mode == "risk_percent":
        terms["atr"] = float(distance) / risk.atr_stop_mult
    return terms


def live_dynamic_decision(engine, row, spec, risk, df, idx, risk_reason, halted,
                          share_sizer, stop_distance_fn):
    """Paper-equivalent live decision using confirmed cash and the completed bar."""
    if "forecast" in spec:
        return live_forecast_decision(engine, row, spec, risk, df, idx, risk_reason, halted)
    price = float(row["close"])
    if risk_reason and engine.position is not None:
        qty = int(round(float(engine.position.shares)))
        return risk_reason, "SELL", qty, {}
    if halted:
        return None, None, 0, {}
    enter, leave = _live_predicates(row, spec, engine.position)
    if engine.position is None and enter:
        equity = engine._calculate_equity(price)
        if share_sizer is None:
            requested = quantity_from_notional(
                cash=engine.cash, price=price, position_size=engine.position_size,
                commission=engine.commission,
            )
        else:
            requested = int(math.floor(float(share_sizer(equity, price, idx))))
        qty = cap_live_buy_quantity(
            requested=requested, cash=engine.cash, price=price,
            commission=engine.commission, risk=risk,
        )
        terms = freeze_live_stop(risk, df, idx, price) if stop_distance_fn is not None else {}
        if stop_distance_fn is not None and terms.get("stop_distance") is None:
            return None, None, 0, {}
        return ("BUY", "BUY", qty, terms) if qty else (None, None, 0, {})
    if engine.position is not None and engine.position.side == "LONG" and leave:
        return "SELL", "SELL", int(round(float(engine.position.shares))), {}
    return None, None, 0, {}


def live_forecast_decision(engine, row, spec, risk, df, idx, risk_reason, halted):
    """Share the v2 target with paper; live still submits a broker order."""
    from .forecast.engine import signed_shares, target_position, _daily_panel
    from .forecast.combine import combine
    from .forecast.vol import ewma_vol

    if risk.timeframe not in (None, "1d"):
        raise ValueError("Forecast replay requires daily history")
    symbol = spec["universe"]["symbols"][0]
    frame = df.iloc[: idx + 1].copy()
    panel = _daily_panel(frame, symbol)
    forecasts = combine(panel, spec["forecast"])
    sigma = ewma_vol(panel.close.where(panel.tradable), spec["forecast"].get("vol_span", 36))
    price = float(row["close"])
    forecast = forecasts.combined[symbol].iat[idx]
    inst_vol = sigma[symbol].iat[idx]
    position = signed_shares(engine.position)
    equity = engine._calculate_equity(price)
    detail = target_position(
        price=price, position=position, sigma=inst_vol, forecast=forecast,
        annual_target=risk.target_annual_vol, capital=equity,
        max_leverage=risk.max_leverage, allow_short=False,
        force_flat=bool(risk_reason) or halted or equity <= 0,
        inertia=float((spec.get("execution") or {}).get("inertia", 0.10)),
        cash=max(0.0, engine.cash),
    )
    delta = int(detail.get("delta") or 0)
    if delta > 0:
        qty = cap_live_buy_quantity(
            requested=delta, cash=engine.cash, price=price,
            commission=engine.commission, risk=risk,
        )
        terms = freeze_live_stop(risk, frame, idx, price) if risk.stop_loss_pct else {}
        return ("BUY", "BUY", qty, {"forecast": detail, **terms}) if qty else (None, None, 0, {})
    if delta < 0 and position > 0:
        return "SELL", "SELL", min(position, -delta), {"forecast": detail}
    return None, None, 0, {"forecast": detail}


def apply_frozen_stop(engine: BacktestEngine, pending: Dict[str, Any]) -> None:
    """Anchor a long stop to confirmed VWAP minus the original decision distance."""
    if pending.get("side") != "BUY" or engine.position is None:
        return
    distance = pending.get("stop_distance")
    if distance is None:
        return
    distance = float(distance)
    vwap = float(engine.position.entry_price)
    stop = vwap - distance
    if not math.isfinite(distance) or distance <= 0 or not math.isfinite(vwap) or vwap <= 0 or not math.isfinite(stop) or stop <= 0:
        raise BrokerError("Missing or invalid frozen stop; reconciliation required")
    engine.position.stop_price = stop


def _require_live_session(db: Session, user_id: int, meta: dict, *, reconcile: bool = False) -> None:
    require_session_storage(db, live=True)
    if meta.get("authorized_user_id") != user_id or not meta.get("symbol"):
        raise BrokerError("Missing live session owner or symbol.")
    broker = _broker_id(meta)
    if not broker or not credentials_present(broker):
        raise BrokerError("Selected broker credentials unavailable.")
    if not reconcile:
        require_live_market(meta)
        require_live_allowed(execution_mode="live", confirm_live=meta.get("confirm_live"),
                             user=db.get(User, user_id))


def require_live_market(meta: Dict[str, Any]) -> None:
    if is_index(meta.get("symbol")) or meta.get("adjusted") or meta.get("basis") == "adjusted":
        raise BrokerError("Index data and adjusted research prices cannot drive live execution.")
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
    portfolio=None,
    portfolio_id=None,
) -> PaperSession:
    if (not math.isfinite(initial_capital) or initial_capital <= 0 or
            not math.isfinite(commission) or not 0 <= commission < 1):
        raise ValueError("Expected positive capital and a commission fraction in [0, 1).")
    strategy = DSLStrategy(spec=spec)
    meta = dict(market_meta or {})
    meta.setdefault("bars_at_start", len(df.index))
    meta.setdefault("execution_mode", "paper")
    # None → use Spec; explicit request value wins (including 0).
    if half_spread is None:
        meta["half_spread"] = float(RiskConfig.from_spec(spec).half_spread or 0.0)
    else:
        meta["half_spread"] = float(half_spread)
    bar_index = 0
    if _execution_mode(meta) == "live":
        require_live_market(meta)
        require_live_sizing(spec, meta)
        meta["authorized_user_id"] = user_id
        _require_live_session(db, user_id, meta)
        meta["account_key"] = audit.account_key(_broker_id(meta))
        policies.resolve(db,user_id,live=True)
        timeframe = normalize_timeframe(meta.get("timeframe") or (spec.get("universe") or {}).get("timeframe")) or "1d"
        meta["timeframe"] = timeframe
        # Warm up on historical lookback; do not trade those bars.
        bar_index = completed_bar_count(df, timeframe)
        meta["warmup_bars"] = bar_index
        meta["peak_equity"] = initial_capital
        meta["halted"] = False
        latest = latest_completed_index(df, timeframe)
        if latest is None:
            raise ValueError("Live execution needs a completed warm-up bar.")
        meta["last_acted_bar"] = _bar_key(df.iloc[latest]["date"])
    elif portfolio is not None:
        from .portfolio.paper import initialize
        require_session_storage(db)
        if portfolio.spec != strategy.spec or portfolio.initial_capital != initial_capital:
            raise ValueError("Inconsistent portfolio configuration")
        initialize(meta, df, portfolio)
    else:
        require_session_storage(db)
        if "forecast" in strategy.spec and len(strategy.spec["universe"]["symbols"]) != 1:
            raise ValueError("A multi-symbol session requires a portfolio panel")
        RiskConfig.from_spec(spec).bind_frame_cadence(df, meta=meta)
        if "forecast" in strategy.spec:
            if strategy.spec["execution"]["capital_mode"] == "fixed":
                raise ValueError("fixed capital is for research only")
            if not (0 <= slippage < 1 and 0 <= meta["half_spread"] < 1-slippage):
                raise ValueError("Invalid forecast spread or slippage")
            if len(df) > MAX_PANEL_BARS or pd.DatetimeIndex(df.date).normalize().has_duplicates:
                raise ValueError("Use bounded daily history for forecast replay")
            meta["engine_state"] = dict(observations=[], cash=initial_capital, shares=0,
                                        peak=initial_capital, capital=initial_capital, pending=None)
            meta.update(peak_equity=initial_capital, halted=False)
        meta["fill"] = fill_timing(strategy.spec)
        if meta["fill"] == "same_close":
            meta["execution_warnings"] = [LEGACY_WARNING]
        preset = strategy.spec.get("execution", {}).get("cost_preset")
        if preset:
            if not (slippage >= 0 and meta["half_spread"] >= 0 and slippage + meta["half_spread"] < 1):
                raise ValueError("Expected nonnegative slippage and half-spread summing to less than one")
            fees = IndiaLedger(preset)
            meta.update(fee_state=fees.state, cost_schedule=fees.schedule, execution_warnings=[FEE_WARNING])
        meta.update(predicate_edges={}, pending_intent=None)
    session = PaperSession(
        user_id=user_id,
        strategy_id=strategy_id,
        portfolio_id=portfolio_id,
        strategy_name=strategy.name,
        spec_json=json.dumps(strategy.spec),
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
        return False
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
        raise StepLeaseLost("Cannot commit without a step lease")
    # A stopped reconciliation can only write a stopped outcome. In particular,
    # it can never use its lease for a submission or an active-state transition.
    allowed = ("stepping", "stopped") if payload.get("status") == "stopped" else ("stepping",)
    # Drop dirty ORM state so a later flush cannot bypass the lease predicate.
    db.expire(session)
    audit.paper_fills(db, session, payload)
    updated = (
        db.query(PaperSession)
        .filter(
            PaperSession.id == session.id,
            PaperSession.status.in_(allowed),
            PaperSession.step_lease == lease,
        )
        .update(payload, synchronize_session=False)
    )
    if updated != 1:
        db.rollback()
        raise StepLeaseLost("Step lease lost; no writes applied")
    from .journal.service import checkpoint
    checkpoint(db, session, payload)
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
        return db.query(PaperSession).filter_by(id=session_id, user_id=user_id, step_lease=lease).first()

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
    return db.query(PaperSession).filter_by(id=session_id, user_id=user_id, step_lease=lease).first()


def release_session_step(db: Session, session: PaperSession, lease: Optional[str] = None) -> None:
    """Release a step only if this worker still owns the lease. Lost leases write nothing."""
    if not lease:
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


def stop_paper_session(db: Session, session: PaperSession, *, reason=None) -> Dict[str, Any]:
    """Revoke the sender's lease before any I/O, preserving its durable intent."""
    changed = db.query(PaperSession).filter_by(id=session.id, user_id=session.user_id).filter(
        PaperSession.status != "stopped"
    ).update({"status": "stopped", "step_lease": None}, synchronize_session=False)
    if changed:
        reason = reason.strip()[:500] if isinstance(reason, str) else ""
        policies.record(db, session, [{"kind": "kill_switch", "reason": "manual_stop",
                                       "comment": reason, "follow_up": not reason}])
    db.commit()
    db.refresh(session)
    if not session.meta().get("pending_order"):
        return session_to_dict(session)
    return reconcile_stopped_session(db, session)


def reconcile_stopped_session(db: Session, session: PaperSession) -> Dict[str, Any]:
    """Claim only a read/settlement lease. Never transition through active/stepping."""
    meta = session.meta()
    if session.status != "stopped" or not meta.get("pending_order") or _execution_mode(meta) != "live":
        raise ValueError("No stopped live order to reconcile")
    require_session_storage(db, live=True)
    if session.step_lease and not _step_is_stale(session):
        raise StepLeaseLost("Reconciliation already in progress")
    lease = _new_step_lease()
    claimed = db.query(PaperSession).filter_by(
        id=session.id, user_id=session.user_id, status="stopped", step_lease=session.step_lease,
        updated_at=session.updated_at, meta_json=session.meta_json,
    ).update({"step_lease": lease, "updated_at": datetime.utcnow()}, synchronize_session=False)
    db.commit()
    if not claimed:
        raise StepLeaseLost("Reconciliation already in progress")
    try:
        return _reconcile_owned(db, session, lease, meta, stopped=True)
    except (BrokerError, ValueError) as error:
        # Stop is durable even if the broker cannot answer. Show the outstanding
        # order, release this lookup lease and allow another owner-only retry.
        commit_owned_session(db, session, lease, {"status": "stopped", "step_lease": None})
        return {**session_to_dict(session), "waiting_for_fill": True,
                "reconciliation_error": sanitize_broker_message(str(error))}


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
    if pending.get("order_id") and str(result.order_id) != str(pending["order_id"]):
        return False
    if pending.get("broker") and result.broker != pending["broker"]:
        return False
    raw = result.raw or {}
    if pending.get("symbol") and raw.get("tradingsymbol"):
        exchange, name = split_exchange_symbol(pending["symbol"])
        symbol = str(raw["tradingsymbol"]).upper()
        if result.broker == "angel":
            symbol = symbol.removesuffix("-EQ")
            name = name.removesuffix("-EQ")
        if symbol != name or (raw.get("exchange") and raw["exchange"] != exchange):
            return False
    if raw.get("quantity") is not None and float(raw["quantity"]) != pending.get("quantity"):
        return False
    filled = result.filled_quantity or 0
    if not (int(pending.get("settled_quantity") or 0) <= filled <= pending["quantity"]):
        return False
    if (result.status or "").lower() in ("filled", "complete") and not filled:
        return False
    tag = raw.get("tag") or raw.get("ordertag") or raw.get("orderTag")
    if tag and pending.get("tag") and str(tag) != str(pending.get("tag")):
        return False
    side = raw.get("transaction_type") or raw.get("transactiontype") or raw.get("side")
    if side and _normalize_broker_side(side) != pending.get("side"):
        return False
    return True


def _reconcile_pending(meta: Dict[str, Any]) -> Optional[OrderResult]:
    pending = meta.get("pending_order") or None
    if not pending:
        return None
    if meta.get("account_key"):
        reconcile.require_profile(get_broker(_broker_id(meta)), meta["account_key"])
    try:
        result = reconcile_order(
            broker=_broker_id(meta),
            order_id=pending.get("order_id"),
            tag=pending.get("tag"),
        )
    except (RequestException, TimeoutError) as exc:
        raise BrokerError("Broker lookup unavailable; reconciliation required") from exc
    if result and not order_matches_intent(result, pending):
        raise BrokerError("Reconciled broker order does not match the pending intent")
    return result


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
    close: Optional[float],
    broker_errors: Optional[List[dict]] = None,
) -> None:
    """One fenced write for the step outcome: book, rejection reason, status, lease release."""
    if broker_errors:
        meta = dict(meta)
        meta["last_broker_errors"] = broker_errors[-5:]
    values = {
        "cash": engine.cash,
        "equity": engine._calculate_equity(close) if close is not None else session.equity,
        "bar_index": bar_index,
        "position_json": json.dumps(_serialize_position(engine.position)),
        "fills_json": json.dumps(fills),
        "equity_json": json.dumps(equity_hist[-500:] if _execution_mode(meta) == "live"
                                  else equity_hist[-MAX_PANEL_BARS:]),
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
) -> int:
    filled = int(result.filled_quantity or 0)
    settled_qty = int(pending.get("settled_quantity") or 0)
    delta = max(0, filled - settled_qty)
    avg = float(result.average_price or 0)
    cum_notional = float(filled) * avg
    settled_notional = float(pending.get("settled_notional") or 0)
    if delta <= 0:
        return 0
    if pending.get("requires_stop") and not pending.get("stop_distance"):
        raise BrokerError("Missing frozen entry protection; reconciliation required")
    if filled > int(pending["quantity"]):
        raise BrokerError("Broker quantity exceeds the intent; reconciliation required")
    delta_notional = cum_notional - settled_notional
    fill_px = delta_notional / delta
    if not math.isfinite(fill_px) or fill_px <= 0:
        raise BrokerError("Missing or invalid confirmed price; reconciliation required")
    if pending.get("side") not in ("BUY", "SELL") or (
        pending["side"] == "SELL" and (engine.position is None or delta > engine.position.shares)
    ):
        raise BrokerError("Fill does not match the session book; reconciliation required")
    _apply_live_fill(
        engine,
        date=date,
        side=pending["side"],
        quantity=delta,
        price=fill_px,
    )
    pending["settled_quantity"] = filled
    pending["settled_notional"] = cum_notional
    apply_frozen_stop(engine, pending)
    fills.append(
        {
            "date": str(date),
            "action": pending.get("action") or pending["side"],
            "side": pending["side"],
            "position": _serialize_position(engine.position),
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
    action: str,
    quantity: int,
    session: PaperSession,
    db: Session,
    bar_index: int,
    bar_key: str,
    price: float,
    decision: dict,
    lease: Optional[str] = None,
    market_protection: bool = False,
) -> OrderResult:
    if quantity <= 0:
        raise BrokerError(f"Refusing live order with non-positive quantity ({quantity})")
    require_step_lease(db, session, lease)
    spec = json.loads(session.spec_json)
    require_live_sizing(spec, meta)
    if side == "BUY":
        risk = RiskConfig.from_spec(spec)
        capped = cap_live_buy_quantity(
            requested=quantity, cash=session.cash, price=price,
            commission=session.commission, risk=risk,
        )
        if capped < quantity:
            decision = dict(decision or {})
            decision["requested_quantity"] = quantity
            decision["capped_quantity"] = capped
            quantity = capped
        if quantity <= 0:
            raise BrokerError("Live BUY exceeds authorized cash")
    _require_live_session(db, session.user_id, meta)
    if meta.get("pending_order"):
        raise BrokerError("Reconcile the existing intent first.")
    if not market_protection:
        from .journal.checklists import enforce
        enforce(db, db.get(User, session.user_id), session)
    order = {"symbol":symbol, "quantity":quantity if side=="BUY" else -quantity, "price":price,
             "cost":quantity*price*session.commission}
    if not policies.live_check(db,session,meta,order,bar_key,"intent"):
        raise BrokerError("Pre-trade risk limit blocked intent")
    product = str(meta.get("broker_product") or "CNC")
    # 20-char broker tag limit; unique per intent so rolling bar indexes cannot collide.
    tag = secrets.token_hex(10)
    intent = {
        "intent_id": tag,
        "tag": tag,
        "symbol": symbol,
        "broker": _broker_id(meta),
        "side": side,
        "action": action,
        "quantity": quantity,
        "bar_index": bar_index,
        "bar_key": bar_key,
        "status": "submitting",
        "order_id": None,
        "settled_quantity": 0,
        "settled_notional": 0.0,
        "reservation":order,
        "requested_quantity": int((decision or {}).get("requested_quantity") or quantity),
        "stop_distance": (decision or {}).get("stop_distance"),
        "requires_stop": side == "BUY" and bool(risk.stop_loss_pct or risk.sizing_mode == "risk_percent"),
        "atr": (decision or {}).get("atr"),
        "atr_stop_mult": (decision or {}).get("atr_stop_mult"),
        "atr_period": (decision or {}).get("atr_period"),
        "decision_price": (decision or {}).get("decision_price") or price,
        "decision_bar": (decision or {}).get("decision_bar", bar_index),
    }
    if intent["requires_stop"] and intent["stop_distance"] is None:
        if risk.stop_loss_pct:
            intent["stop_distance"] = float(intent["decision_price"]) * risk.stop_loss_pct / 100
        else:
            raise BrokerError("Missing entry protection")
    meta["pending_order"] = intent
    meta["last_acted_bar"] = bar_key
    audit.live(db, session, meta, intent, "submitting", detail=decision)
    # Durable intent before broker I/O. The step outcome is persisted once, later.
    commit_owned_session(db, session, lease, {"meta_json": json.dumps(meta), "status": "stepping"})

    require_step_lease(db, session, lease)
    try:
        approved = policies.live_check(db, session, meta, order, bar_key, "execution")
    except ValueError as exc:
        # A policy removed between reservation and dispatch is a known non-send.
        event = {"kind":"limit_block", "stage":"execution", "date":bar_key, "reasons":[str(exc)]}
        policies.record(db, session, [event])
        meta["risk_events"] = [event]
        approved = False
    if approved:
        try:
            reconcile.require_account(db, session, meta, order)
        except BrokerError:
            event = {"kind":"limit_block", "stage":"execution", "date":bar_key,
                     "reasons":["reconciliation_required"]}
            policies.record(db, session, [event])
            meta["risk_events"] = [event]
            approved = False
    if not approved:
        audit.live(db, session, meta, intent, "blocked")
        meta["pending_order"] = None
        raise BrokerError("Pre-trade risk limit blocked execution")
    try:
        _require_live_session(db, session.user_id, meta)
        require_step_lease(db, session, lease)
        get_broker(_broker_id(meta))
        result = submit_and_reconcile(
            symbol=symbol,
            side=side,
            quantity=quantity,
            broker=_broker_id(meta),
            product=product,
            tag=tag,
            market_protection=market_protection,
        )
    except BrokerTimeoutError:
        require_step_lease(db, session, lease)
        intent["status"] = "uncertain"
        audit.live(db, session, meta, intent, "uncertain")
        meta["pending_order"] = intent
        raise
    except BrokerError:
        require_step_lease(db, session, lease)
        intent["status"] = "error"
        audit.live(db, session, meta, intent, "error")
        meta["pending_order"] = intent
        raise

    require_step_lease(db, session, lease)
    if not order_matches_intent(result, intent):
        intent["status"] = "mismatch"
        audit.live(db, session, meta, intent, "mismatch")
        meta["pending_order"] = intent
        raise BrokerError("Broker order does not match the submitted intent")

    # Ack stays in memory until the single terminal write settles fill and position.
    intent["order_id"] = result.order_id
    intent["status"] = result.status or "open"
    intent["filled_quantity"] = int(result.filled_quantity or 0)
    meta["pending_order"] = intent
    return result


def _restore_book(engine, session, meta, live):
    engine.cash = session.cash
    engine.halted = bool(meta.get("halted"))
    engine.peak_equity = float(meta.get("peak_equity") or session.equity or session.initial_capital)
    pos = json.loads(session.position_json or "null")
    if pos:
        if live and pos["side"] != "LONG":
            raise BrokerError("Live sessions support long positions only")
        engine.position = Position(
            entry_date=pd.to_datetime(pos["entry_date"]),
            entry_price=pos["entry_price"],
            shares=pos["shares"],
            side=pos["side"],
            stop_price=pos.get("stop_price"),
            take_price=pos.get("take_price"),
        )
    return json.loads(session.fills_json or "[]"), json.loads(session.equity_json or "[]")


def _reconcile_owned(db, session, lease, meta, *, stopped):
    """Settle only an existing intent. No candles, strategy, or order submission."""
    _require_live_session(db, session.user_id, meta, reconcile=True)
    pending = meta["pending_order"]
    engine = BacktestEngine(initial_capital=session.initial_capital, commission=session.commission)
    fills, equity_hist = _restore_book(engine, session, meta, live=True)
    result = _reconcile_pending(meta)
    mark = None
    errors = []
    if result:
        # This is the time of observation, not a synthetic exchange timestamp.
        delta = _settle_fill_delta(engine, pending, result, date=pd.Timestamp.now(tz="Asia/Kolkata"),
                                   fills=fills)
        if delta:
            mark = float(result.average_price)
        pending.update(order_id=result.order_id or pending.get("order_id"),
                       status=result.status, filled_quantity=result.filled_quantity)
        audit.live(db, session, meta, pending, result.status or "unknown", fill=fills[-1] if delta else None)
        if result.is_terminal():
            meta["pending_order"] = None
            meta["last_order"] = {
                "order_id": pending["order_id"], "status": result.status,
                "filled_quantity": int(result.filled_quantity or 0),
                "average_price": result.average_price, "tag": pending.get("tag"),
            }
            status = result.status.lower()
            if status == "rejected" or (status == "cancelled" and not result.filled_quantity):
                errors.append(result.to_dict())

    _persist_step_outcome(
        db, session, lease, engine=engine, fills=fills, equity_hist=equity_hist, meta=meta,
        bar_index=session.bar_index, status="stopped" if stopped or errors else "active",
        close=mark, broker_errors=errors,
    )
    out = session_to_dict(session, total_bars=meta.get("bars"))
    if out["pending_order"]:
        out["waiting_for_fill"] = True
    if errors:
        out["broker_errors"] = errors
    return out


def step_paper_session(
    db: Session,
    session: PaperSession,
    df: Optional[pd.DataFrame],
    bars: int = 1,
    *,
    exhaust_completes: bool = True,
    lease: Optional[str] = None,
) -> Dict[str, Any]:
    """Direct callers claim their own lease; never borrow another worker's token."""
    require_session_storage(db, live=_execution_mode(session.meta()) == "live")
    if not lease:
        if session.status != "active":
            raise StepLeaseLost("A stepping session requires its original lease")
        session = claim_session_for_step(db, session.id, session.user_id)
        if session is None:
            raise StepLeaseLost("Session is not available for stepping")
        lease = session.step_lease
    require_step_lease(db, session, lease)
    try:
        return _step_owned(db, session, df, bars, exhaust_completes, lease)
    except StepLeaseLost:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        release_session_step(db, session, lease)
        raise


def _forecast_frame(df, meta, session, engine):
    """Restore the exact estimator prefix, not a vendor's revised or rolling history."""
    from .forecast.engine import signed_shares
    state = meta.get("engine_state")
    if (not isinstance(state, dict) or len(state.get("observations", [])) != session.bar_index
            or state.get("cash") != engine.cash or state.get("shares") != signed_shares(engine.position)
            or state.get("peak") != engine.peak_equity or state.get("pending") != meta.get("pending_intent")):
        raise ValueError("Missing or inconsistent forecast checkpoint")
    columns = ["date","open","high","low","close","volume","tradable"]
    if "tradable" not in df:
        df = df.assign(tradable=True)
    current = df[columns].copy()
    if not state["observations"]:
        return current.reset_index(drop=True)
    prefix = pd.DataFrame(state["observations"], columns=columns)
    prefix["date"] = pd.to_datetime(prefix.date)
    # ISO snapshots retain the offset, not the provider's named timezone.
    # Concatenating those as-is produces an object column on restart.
    if prefix.date.dt.tz is not None and current.date.dt.tz is not None:
        prefix["date"] = prefix.date.dt.tz_convert(current.date.dt.tz)
    new = current.loc[current.date > prefix.date.iat[-1]]
    return pd.concat([prefix, new], ignore_index=True)


def _step_owned(db, session, df, bars, exhaust_completes, lease):
    meta = session.meta() if hasattr(session, "meta") else json.loads(session.meta_json or "{}")
    live = _execution_mode(meta) == "live"
    if live and meta.get("pending_order"):
        return _reconcile_owned(db, session, lease, meta, stopped=False)
    if not live and meta.get("reconciliation_required"):
        raise ValueError("Paper ledger mismatch; reconcile before stepping")
    if df is None:
        raise ValueError("No pending order to reconcile")
    if not live and "portfolio_config" in meta:
        from .portfolio.paper import step_owned
        return step_owned(db, session, df, bars, exhaust_completes, lease)
    spec = json.loads(session.spec_json)
    strategy = DSLStrategy(spec=spec)
    spec = strategy.spec
    risk = RiskConfig.from_spec(spec)
    symbol = str(meta.get("symbol") or (spec.get("universe") or {}).get("symbols", ["RELIANCE"])[0])
    # Live warmup / bar completion still uses the session fetch interval.
    timeframe = str(meta.get("timeframe") or (spec.get("universe") or {}).get("timeframe") or "1d")
    if live:
        require_live_sizing(spec, meta)
        if not meta.get("last_acted_bar") or "halted" not in meta or "peak_equity" not in meta:
            raise BrokerError("Live session missing completed-bar watermark or risk state")
        signals_df = _compute_indicators(df, spec)
        _require_live_session(db, session.user_id, meta)
        if live_dynamic_enabled():
            risk.bind_frame_cadence(
                df, meta=meta, spec=spec, request_timeframe=meta.get("explicit_timeframe"),
            )
            share_sizer, stop_distance_fn = risk.execution_hooks(signals_df)
        else:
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

    fills, equity_hist = _restore_book(engine, session, meta, live)
    if not live:
        if "forecast" in spec:
            if spec["execution"]["capital_mode"] == "fixed":
                raise ValueError("fixed capital is for research only")
            df = _forecast_frame(df, meta, session, engine)
        replay = strategy.prepare_replay(engine, df, meta)
        replay.gate = policies.session_gate(db,session,meta,spec)
        signals_df = replay.data
    broker_errors: List[dict] = []
    peak_equity = float(meta.get("peak_equity") or session.equity or session.initial_capital)
    halted = bool(meta.get("halted"))

    completed = (completed_bar_count(signals_df, timeframe)
                 if live or not exhaust_completes else len(signals_df))
    last_acted = meta.get("last_acted_bar")
    live_idx: Optional[int] = None

    if live:
        account_limits = policies.resolve(db,session.user_id,session,live=True,custom=spec.get("risk_limits"))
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
            if not bool(df.iloc[live_idx].get("tradable", True)) or (not _bar_after(cand_key, last_acted)) or (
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
        if meta.get("last_simulated_bar"):
            # A rolling lookback can lose its oldest bar while keeping the same length.
            start = next((i for i, ts in enumerate(signals_df.date)
                          if _bar_after(ts, meta["last_simulated_bar"])), len(signals_df))
        end = min(completed, start + max(1, bars))
        if start >= completed:
            commit_owned_session(db, session, lease, {
                "status": "completed" if exhaust_completes else "active", "step_lease": None,
            })
            out = session_to_dict(session, total_bars=len(signals_df))
            out["waiting_for_bar"] = False if exhaust_completes else True
            return out

    for idx in range(start, end):
        if session.status == "stopped":
            break
        if not live:
            point = replay.step(idx)
            equity_hist.append({**point, "date": str(point["date"]), "execution_mode": "paper",
                                "high": float(df.high.iat[idx]), "low": float(df.low.iat[idx])})
            continue
        row = signals_df.iloc[idx]
        date = row["date"]
        close = float(row["close"])
        high = float(row["high"]) if "high" in row and pd.notna(row["high"]) else close
        low = float(row["low"]) if "low" in row and pd.notna(row["low"]) else close
        signal = int(row["signal"]) if "signal" in row and pd.notna(row["signal"]) else 0
        key = _bar_key(date)
        engine._bar_iloc = idx

        broker_fill: Optional[dict] = None

        risk_reason, peak_equity = _risk_exit_reason(engine, risk, close, peak_equity)
        gate = Gate(account_limits,session.initial_capital,meta.get("limit_state"))
        gate.mark(key,engine._calculate_equity(close))
        if risk_reason:
            gate.event("dd_halt" if risk_reason=="MAX_DD" else "stop_hit",key,reason=risk_reason)
        policies.checkpoint(db,session,meta,gate)
        if risk_reason == "MAX_DD":
            halted = True
        frozen = {}
        if live_dynamic_enabled():
            traded, intended_side, intended_qty, frozen = live_dynamic_decision(
                engine, row, spec, risk, signals_df, idx, risk_reason, halted,
                share_sizer, stop_distance_fn,
            )
        else:
            traded, intended_side, intended_qty = fixed_decision(engine, row, spec, risk_reason, halted)
        if traded in ("BUY", "SELL"):
            signal = 1 if traded == "BUY" else -1

        if live and traded and intended_side:
            if intended_qty <= 0:
                traded = None
            else:
                try:
                    result = _submit_live(
                        meta=meta,
                        symbol=symbol,
                        side=intended_side,
                        action=traded,
                        quantity=intended_qty,
                        session=session,
                        db=db,
                        bar_index=idx,
                        bar_key=key,
                        price=close,
                        decision={"observations":audit.observations(df.iloc[:idx+1]), "cash":engine.cash,
                                  "position":_serialize_position(engine.position), "peak":peak_equity,
                                  "requested_quantity": intended_qty, **frozen},
                        lease=lease,
                    )
                    last_acted = key
                    broker_fill = result.to_dict()
                    broker_fill["side"] = intended_side
                    broker_fill["requested_quantity"] = intended_qty
                    pending = meta.get("pending_order") or {}
                    status_now = (result.status or "").lower()
                    delta = _settle_fill_delta(
                        engine,
                        pending,
                        result,
                        date=date,
                        fills=fills,
                    )
                    audit.live(db, session, meta, pending, status_now or "unknown",
                               fill=fills[-1] if delta else None)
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
                    if not meta.get("pending_order"):
                        session.status = "stopped"
                    break

        tradable = bar_tradable(row)
        mark = close
        if not live and not tradable:
            prior = next((p.get("mark", p.get("close")) for p in reversed(equity_hist)
                          if p.get("tradable", True)), None)
            if prior is not None:
                mark = float(prior)
        eq = engine.cash if engine.position is None else engine._calculate_equity(mark)
        peak_equity = max(peak_equity, eq)
        point = {
            "date": str(date),
            "equity": eq,
            "cash": engine.cash,
            "close": close,
            "mark": mark,
            "tradable": tradable,
            "signal": signal,
            "bar_index": idx,
            "execution_mode": "live",
            "high": high,
            "low": low,
        }
        equity_hist.append(point)
        meta["last_acted_bar"] = key

    next_bar_index = session.bar_index
    if not live:
        fills.extend(replay.fills)
        audit.policy_change(meta, replay.gate, session.bar_index)
        if "forecast" not in spec:
            audit.capture(meta, df, start, end)
        policies.checkpoint(db,session,meta,replay.gate)
        if "forecast" in spec:
            from .web import json_safe
            meta["engine_state"] = dict(observations=json_safe(df.iloc[:end].to_dict("records")),
                                        shares=point["shares"], pending=replay.pending, cash=engine.cash,
                                        peak=engine.peak_equity, capital=point["detail"]["capital"])
            if replay.protection:
                meta["engine_state"]["protection"] = json_safe(replay.protection.state)
        meta.update(predicate_edges=replay.edges, pending_intent=replay.pending,
                    fill=replay.timing, execution_warnings=replay.warnings,
                    last_mark=replay.last_mark, last_dd=replay.last_dd)
        if engine.cost_ledger is not None:
            meta["fee_state"] = engine.cost_ledger.state
        if not exhaust_completes:
            meta["last_simulated_bar"] = _bar_key(signals_df.date.iat[end - 1])
        next_bar_index = end
    elif live_idx is not None:
        next_bar_index = max(session.bar_index, completed)

    mark_idx = live_idx if live and live_idx is not None else min(max(next_bar_index, 1), len(signals_df)) - 1
    last_close = float(signals_df.iloc[mark_idx]["close"])
    if not live:
        confirmed = last_tradable_row(signals_df.iloc[: max(next_bar_index, 1)])
        if confirmed is not None:
            last_close = float(confirmed["close"])
    next_status = session.status

    if (not live) and next_bar_index >= len(signals_df) and exhaust_completes and next_status in (
        "active",
        "stepping",
    ):
        if replay.legacy and engine.position is not None:
            fill = replay.finish_legacy()
            fills.append(fill)
            last_close = float(fill["close"])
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
    elif not exhaust_completes and session.bar_index >= completed and session.status == "active":
        out["waiting_for_bar"] = True
    return out


def session_to_dict(session: PaperSession, total_bars: Optional[int] = None) -> Dict[str, Any]:
    meta = session.meta() if hasattr(session, "meta") else json.loads(session.meta_json or "{}")
    public_meta = dict(meta)
    public_meta.pop("pending_order", None)
    public_meta.pop("fee_state", None)
    public_meta.pop("engine_state", None)
    for private in ("account_key", "audit_observations", "audit_limits"):
        public_meta.pop(private, None)
    pending = meta.get("pending_order")
    return {
        "id": session.id,
        "strategy_name": session.strategy_name,
        "strategy_id": session.strategy_id,
        "portfolio_id": session.portfolio_id,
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
        "pending_intent": meta.get("pending_intent"),
        "pending_order": (
            {
                "order_id": pending.get("order_id"),
                "status": pending.get("status"),
                "side": pending.get("side"),
                "filled_quantity": pending.get("filled_quantity"),
            }
            if pending
            else None
        ),
        "broker_errors": list(meta.get("last_broker_errors") or []),
        "created_at": session.created_at.isoformat() if session.created_at else None,
    }


def execute_frozen_intent(
    db: Session,
    session: PaperSession,
    *,
    symbol: str,
    side: str,
    action: str,
    quantity: int,
    price: float,
    decision: dict,
    lease: Optional[str] = None,
    bar_key: Optional[str] = None,
    bar_index: Optional[int] = None,
) -> Dict[str, Any]:
    """Send one already-sized ticket through the fenced live submit path."""
    require_session_storage(db, live=True)
    if not lease:
        if session.status != "active":
            raise StepLeaseLost("A stepping session requires its original lease")
        session = claim_session_for_step(db, session.id, session.user_id)
        if session is None:
            raise StepLeaseLost("Session is not available for stepping")
        lease = session.step_lease
    require_step_lease(db, session, lease)
    meta = session.meta()
    if _execution_mode(meta) != "live":
        release_session_step(db, session, lease)
        raise BrokerError("Ticket execution requires a live session")
    if meta.get("pending_order"):
        return _reconcile_owned(db, session, lease, meta, stopped=False)
    engine = BacktestEngine(
        initial_capital=session.initial_capital,
        commission=session.commission,
        slippage=0.0,
        position_size=RiskConfig.from_spec(json.loads(session.spec_json)).position_size,
        allow_short=False,
    )
    fills, equity_hist = _restore_book(engine, session, meta, True)
    broker_errors: List[dict] = []
    try:
        result = _submit_live(
            meta=meta,
            symbol=symbol,
            side=side,
            action=action,
            quantity=quantity,
            session=session,
            db=db,
            bar_index=session.bar_index if bar_index is None else bar_index,
            bar_key=bar_key or meta.get("last_acted_bar") or "",
            price=price,
            decision=decision,
            lease=lease,
            market_protection=True,
        )
        pending = meta.get("pending_order") or {}
        status_now = (result.status or "").lower()
        delta = _settle_fill_delta(
            engine, pending, result, date=pd.Timestamp.now(tz="Asia/Kolkata"), fills=fills
        )
        audit.live(db, session, meta, pending, status_now or "unknown", fill=fills[-1] if delta else None)
        meta["pending_order"] = pending
        if status_now in ("rejected",) or (
            status_now == "cancelled" and int(result.filled_quantity or 0) <= 0
        ):
            broker_errors.append(result.to_dict())
            meta["pending_order"] = None
            session.status = "stopped"
        elif result.is_terminal() or result.is_filled():
            meta["pending_order"] = None
        mark = float(result.average_price or price)
        _persist_step_outcome(
            db,
            session,
            lease,
            engine=engine,
            fills=fills,
            equity_hist=equity_hist,
            meta=meta,
            bar_index=session.bar_index if bar_index is None else bar_index,
            status="stopped" if broker_errors else "active",
            close=mark,
            broker_errors=broker_errors,
        )
        out = session_to_dict(session)
        out["broker"] = result.to_dict()
        return out
    except BrokerTimeoutError:
        require_step_lease(db, session, lease)
        _persist_step_outcome(
            db,
            session,
            lease,
            engine=engine,
            fills=fills,
            equity_hist=equity_hist,
            meta=meta,
            bar_index=session.bar_index if bar_index is None else bar_index,
            status="active",
            close=price,
        )
        raise
    except StepLeaseLost:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        release_session_step(db, session, lease)
        raise
