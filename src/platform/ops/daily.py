"""After-close NSE plans. The only advancing path is a single due paper bar."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pandas as pd
from requests import RequestException
from sqlalchemy import exists

from ...backtest_engine import BacktestEngine
from .. import limits, paper
from ..broker.base import BrokerError
from ..data.quality import CALENDAR, adjacent, daily_checks, session_hours
from ..db import (
    OpsRun,
    OpsTarget,
    OpsTicket,
    PaperSession,
    User,
    require_session_storage,
)
from ..dsl_strategy import _compute_indicators
from ..marketdata.base import IST, MarketDataError
from ..portfolio.spec import PortfolioSpec
from ..portfolio_risk import policies
from ..risk import RiskConfig
from ..web import json_safe
from . import alerts, audit, reconcile
from .reconcile import Conflict


def now():
    return pd.Timestamp.now(tz=IST)


def _utc():
    return datetime.now(UTC).replace(tzinfo=None)


def record_steps(point, symbol):
    """Project actual engine inputs, not a second estimate. N/A fields stay null for v1."""
    detail = point.get("detail", {})
    rows = detail if "marks" in point else {symbol: detail}
    prices = point.get("marks", {symbol: point.get("close")})
    steps = []

    def add(name, inputs, result):
        steps.append(
            {
                "name": name,
                "as_of": str(point["date"]),
                "inputs": inputs,
                "result": result,
            }
        )

    def fields(*keys):
        return {s: {k: d.get(k) for k in keys} for s, d in rows.items()}

    add(
        "account",
        {"currency": "INR"},
        {k: point.get(k) for k in ("cash", "equity", "positions", "shares")},
    )
    add("cash_vol", fields("capital", "annual_target"), fields("daily_cash_vol"))
    add("prices", list(prices), prices)
    add("instrument_vol", fields("price", "sigma"), fields("icv"))
    add(
        "forecasts",
        {s: d.get("inputs", {}).get("rules") for s, d in rows.items()},
        fields("inputs") if detail else point.get("signal"),
    )
    add("combined", fields("inputs"), fields("forecast"))
    add("vol_scalar", fields("daily_cash_vol", "icv"), fields("scalar"))
    add("subsystem", fields("forecast", "scalar"), fields("subsystem"))
    add("portfolio_target", fields("subsystem", "weight", "idm"), fields("desired"))
    add("rounding", fields("desired", "leverage_limit"), fields("target"))
    add(
        "trade",
        fields("position", "target", "inertia", "delta", "reason"),
        point.get("pending_intent"),
    )
    return json_safe(steps)


def _live_point(row, frame, fresh):
    """Read-only decision. No broker API, fills, watermark writes or next-day quote."""
    meta, spec = row.meta(), json.loads(row.spec_json)
    paper.require_live_market(fresh)
    paper.require_live_sizing(spec, meta)
    if meta.get("pending_order") or not paper._bar_after(
        frame.date.iat[-1], meta["last_acted_bar"]
    ):
        raise ValueError("Pending order or already consumed decision")
    risk = RiskConfig.from_spec(spec)
    book = BacktestEngine(
        initial_capital=row.initial_capital,
        position_size=risk.position_size,
        commission=row.commission,
    )
    paper._restore_book(book, row, meta, True)
    signals = _compute_indicators(frame, spec)
    bar = signals.iloc[-1]
    close = float(bar.close)
    reason, peak = paper._risk_exit_reason(book, risk, close, book.peak_equity)
    frozen = {}
    if paper.live_dynamic_enabled():
        risk.bind_frame_cadence(signals, meta=meta, spec=spec)
        share_sizer, stop_distance_fn = risk.execution_hooks(signals)
        action, side, qty, frozen = paper.live_dynamic_decision(
            book, bar, spec, risk, signals, len(signals) - 1, reason,
            book.halted or reason == "MAX_DD", share_sizer, stop_distance_fn,
        )
    else:
        action, side, qty = paper.fixed_decision(
            book, bar, spec, reason, book.halted or reason == "MAX_DD"
        )
    intent = (
        {
            "action": action,
            "side": side,
            "quantity": qty,
            "decision_price": close,
            "decision_date": paper._bar_key(bar.date),
            "decision_bar": len(frame) - 1,
            **frozen,
        }
        if qty
        else None
    )
    return {
        "date": bar.date,
        "close": close,
        "cash": row.cash,
        "equity": book._calculate_equity(close),
        "shares": book.position.shares if book.position else 0,
        "signal": action,
        "pending_intent": intent,
        "observations": audit.observations(frame),
        "peak": peak,
    }


def _paper_point(db, row, frame, day, mode):
    history = json.loads(row.equity_json)
    last = paper._ist(history[-1]["date"]).date() if history else None
    if last != day:
        if mode != "paper_auto" or last != adjacent(day, -1):
            raise ValueError(
                "Warm paper through the previous session (or today for semi); no catch-up"
            )
        if not hasattr(frame, "symbols") and paper.completed_bar_count(
            frame, "1d"
        ) != len(frame):
            raise Conflict("Incomplete paper bar")
        claimed = paper.claim_session_for_step(db, row.id, row.user_id)
        if not claimed:
            raise Conflict("Session busy")
        lease = claimed.step_lease
        if (
            paper._execution_mode(claimed.meta()) != "paper"
            or json.loads(claimed.equity_json) != history
        ):
            paper.release_session_step(db, claimed, lease)
            raise Conflict("Paper history changed")
        paper.step_paper_session(
            db, claimed, frame, bars=1, lease=lease, exhaust_completes=False
        )
        db.refresh(row)
        history = json.loads(row.equity_json)
    point = history[-1]
    if paper._ist(point["date"]).date() != day:
        raise Conflict("Incomplete paper checkpoint")
    return point


def _plan(db, user, row, mode, day):
    from ..routes import _frame_for_session

    status = reconcile.reconcile(db, user, row)
    if not status["matched"] or status.get("pending"):
        raise ValueError("Review reconciliation or outstanding orders")
    db.commit()
    meta = row.meta()
    live = paper._execution_mode(meta) == "live"
    symbol = meta.get("symbol") or json.loads(row.spec_json)["universe"]["symbols"][0]
    frame, fresh = _frame_for_session(row)
    if "portfolio_config" in meta:
        quality = [
            daily_checks(frame.frame(s), frame.meta[s], day, s) for s in frame.symbols
        ]
    else:
        quality = [daily_checks(frame, fresh, day, symbol)]
    limits.remaining()
    point = (
        _live_point(row, frame, fresh)
        if live
        else _paper_point(db, row, frame, day, mode)
    )
    steps = record_steps(point, symbol)
    info = {"calendar": CALENDAR, "quality": quality, "live": live, "reconciled": True}
    intent = None
    if mode == "semi" and point.get("pending_intent") and "portfolio_config" in meta:
        info["basket_proposal"] = point["pending_intent"]
    elif mode == "semi" and point.get("pending_intent"):
        intent = {
            "version": 2 if live and paper.live_dynamic_enabled() else 1,
            "session_id": row.id,
            "symbol": symbol,
            "live": live,
            "account": meta.get("account_key"),
            "spec_hash": hashlib.sha256(row.spec_json.encode()).hexdigest(),
            "decision": point["pending_intent"],
            "bar": paper._bar_key(point["date"]),
            "next_session": adjacent(day, 1).isoformat(),
            "side": point["pending_intent"].get("side")
            or ("BUY" if point["pending_intent"].get("action") == "BUY" else "SELL"),
            "max_quantity": point["pending_intent"]["quantity"],
        }
        if live:
            intent.update(
                observations=point["observations"],
                cash=row.cash,
                position=json.loads(row.position_json),
                peak=point["peak"],
                limits={
                    scope: policies.settings(db, user.id, scope, key)["version"]
                    for scope, key in (("account", 0), ("session", row.id))
                },
            )
    return steps, info, intent


def describe(db, uid, run_id):
    pair = (
        db.query(OpsRun, OpsTarget)
        .join(OpsTarget, OpsTarget.id == OpsRun.target_id)
        .filter(OpsRun.user_id == uid, OpsRun.id == run_id, OpsTarget.user_id == uid)
        .first()
    )
    if not pair:
        raise LookupError
    run, target = pair
    ticket = db.query(OpsTicket).filter_by(run_id=run.id, user_id=uid).first()
    return {
        "id": run.id,
        "session_date": run.session_date,
        "session_id": target.session_id,
        "mode": target.mode,
        "status": run.status,
        "steps": json.loads(run.steps_json),
        "detail": json.loads(run.detail_json),
        "ticket": {"status": ticket.status, "intent": json.loads(ticket.intent_json)}
        if ticket
        else None,
    }


def history(db, uid):
    runs = (
        db.query(OpsRun.id, OpsRun.session_date, OpsRun.status, OpsTarget.session_id)
        .join(OpsTarget, OpsRun.target_id == OpsTarget.id)
        .filter(OpsRun.user_id == uid, OpsTarget.user_id == uid)
    )
    return {
        "runs": [dict(r._mapping) for r in runs.order_by(OpsRun.id.desc()).limit(100)],
        "targets": [
            {"session_id": t.session_id, "mode": t.mode, "scheduled": t.scheduled}
            for t in db.query(OpsTarget).filter_by(user_id=uid)
        ],
    }


def decide(db, uid, run_id, approve):
    plan = describe(db, uid, run_id)
    if not plan["ticket"]:
        raise LookupError
    intent = plan["ticket"]["intent"]
    row = reconcile.owned(db, uid, plan["session_id"])
    if approve and (
        row.status != "active"
        or now().date().isoformat() != plan["session_date"]
        or hashlib.sha256(row.spec_json.encode()).hexdigest() != intent["spec_hash"]
    ):
        raise Conflict("Expired ticket or changed session")
    q = db.query(OpsTicket).filter_by(user_id=uid, run_id=run_id, status="proposed")
    if not q.update(
        {"status": "approved" if approve else "rejected", "decided_at": _utc()}
    ):
        raise Conflict("Ticket already decided")
    from ..journal.service import ticket
    ticket(db.connection(), uid, run_id, "approved" if approve else "rejected", intent)
    db.commit()
    return describe(db, uid, run_id)


def _eligible(row, day):
    meta = row.meta()
    timeframe = meta.get("timeframe") or json.loads(row.spec_json).get("universe", {}).get(
        "timeframe", "1d"
    )
    if meta.get("execution_session") == "intraday_open_close" or timeframe != "1d":
        return False
    if "portfolio_config" in meta:
        config = PortfolioSpec(**meta["portfolio_config"])
        if config.preset == "asset_allocator":
            return (
                config.review(day)
                and adjacent(day, 1).isocalendar()[:2] != day.isocalendar()[:2]
            )
    return True


def _closed(day, clock):
    try:
        hours = session_hours(day)
    except ValueError:
        return False
    return hours is not None and clock.time() > hours[1]


def _finish(db, run_id, uid, lease, status, detail, steps=(), intent=None):
    run = (
        db.query(OpsRun)
        .filter_by(id=run_id, user_id=uid, lease=lease)
        .with_for_update()
        .first()
    )
    if not run:
        raise Conflict("Lost daily run lease")
    run.status, run.lease, run.expires_at = status, None, None
    run.detail_json = json.dumps(json_safe(detail), allow_nan=False)
    run.steps_json = json.dumps(steps, allow_nan=False)
    if status != "retry":
        run.finished_at = _utc()
        if intent:
            db.add(
                OpsTicket(
                    user_id=uid,
                    run_id=run_id,
                    status="proposed",
                    intent_json=json.dumps(json_safe(intent), allow_nan=False),
                )
            )
        alerts.emit(
            db,
            run,
            detail.get("reason")
            or ("Ticket proposed" if intent else "Paper or plan complete"),
            "warning" if status == "blocked" else "info",
        )
    db.commit()
    if status != "retry":
        alerts.notify(status)


@limits.bounded
def run(db, user, data, *, cron=False):
    if not isinstance(data, dict) or set(data) - {"session_id", "mode", "scheduled"}:
        raise ValueError("Expected session, mode and optional schedule")
    mode = data.get("mode")
    if (
        mode not in ("semi", "paper_auto")
        or type(data.get("scheduled", False)) is not bool
    ):
        raise ValueError("Select semi or paper_auto and a boolean schedule")
    uid = user.id
    policies.lock_owner(db, uid)
    row = reconcile.owned(db, uid, data.get("session_id"))
    meta = row.meta()
    live = paper._execution_mode(meta) == "live"
    require_session_storage(db, live=live or cron or data.get("scheduled", False))
    if live and mode != "semi" or not live and meta.get("fill") == "same_close":
        raise ValueError("Use semi for live; paper needs next-event execution")
    target = db.query(OpsTarget).filter_by(user_id=uid, session_id=row.id).first()
    if cron and (not target or not target.scheduled or target.mode != mode):
        db.rollback()
        return {"skipped": True}
    if not target:
        target = OpsTarget(user_id=uid, session_id=row.id, mode=mode)
        db.add(target)
        db.flush()
    if target.mode != mode:
        raise Conflict("Use the original mode for this session")
    if "scheduled" in data:
        if data["scheduled"] and meta.get("resolved_source") != "live":
            raise ValueError("Scheduling requires a forward feed")
        target.scheduled = data["scheduled"]
    clock = now()
    day = clock.date()
    if (
        data.get("scheduled") is False
        or not _closed(day, clock)
        or not _eligible(row, day)
    ):
        db.commit()
        return {"skipped": True}
    key = {
        "user_id": uid,
        "target_id": target.id,
        "session_date": day.isoformat(),
        "phase": "close",
    }
    claim = db.query(OpsRun).filter_by(**key).with_for_update().first()
    if claim and claim.finished_at:
        db.commit()
        return {"run": describe(db, uid, claim.id)}
    if claim and claim.lease and claim.expires_at > _utc():
        raise Conflict("Daily run in progress")
    if row.status != "active":
        raise Conflict("Session inactive or busy")
    if not claim:
        claim = OpsRun(**key)
        db.add(claim)
    lease = uuid4().hex
    claim.status, claim.lease = "running", lease
    claim.expires_at = _utc() + timedelta(seconds=90)
    db.flush()
    run_id = claim.id
    db.commit()
    try:
        steps, detail, intent = _plan(db, user, row, mode, day)
        limits.remaining()
    except (
        MarketDataError,
        BrokerError,
        RequestException,
        TimeoutError,
        paper.StepLeaseLost,
        limits.ProviderUnavailable,
        Conflict,
    ) as exc:
        db.rollback()
        _finish(
            db,
            run_id,
            uid,
            lease,
            "retry",
            {"reason": "Session busy or unavailable; retry"},
        )
        raise limits.ProviderUnavailable("Session busy or unavailable; retry") from exc
    except (ValueError, limits.InsufficientData) as exc:
        db.rollback()
        _finish(db, run_id, uid, lease, "blocked", {"reason": str(exc)})
    else:
        _finish(db, run_id, uid, lease, "complete", detail, steps, intent)
    return {"run": describe(db, uid, run_id)}


@limits.bounded
def scheduled(db):
    """Completed target keys are the durable cursor, including across cold starts."""
    clock = now()
    day = clock.date()
    if not _closed(day, clock):
        return {"processed": 0}
    done = exists().where(
        OpsRun.target_id == OpsTarget.id,
        OpsRun.session_date == day.isoformat(),
        OpsRun.phase == "close",
        OpsRun.finished_at.isnot(None),
    )
    targets = (
        db.query(OpsTarget)
        .join(PaperSession, PaperSession.id == OpsTarget.session_id)
        .filter(
            OpsTarget.scheduled.is_(True),
            PaperSession.status == "active",
            PaperSession.user_id == OpsTarget.user_id,
            ~done,
        )
    )
    processed = deferred = 0
    for t in targets.order_by(OpsTarget.id).limit(100).all():
        if limits.remaining() < 2:
            break
        try:
            result = run(
                db,
                db.get(User, t.user_id),
                {"session_id": t.session_id, "mode": t.mode},
                cron=True,
            )
            processed += int("run" in result)
        except (ValueError, limits.LimitExceeded, limits.ProviderUnavailable):
            db.rollback()
            deferred += 1
    return {"processed": processed, "deferred": deferred}
