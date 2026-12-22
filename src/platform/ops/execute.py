"""In-session execution of approved daily tickets. Frozen quantities only."""

import hashlib
import json
import math
import os
from datetime import datetime, time, timedelta
from uuid import uuid4

import pandas as pd
from requests import RequestException

from .. import limits, paper
from ..journal.checklists import bind_account, enforce, fee_card
from ..broker.base import BrokerError, BrokerTimeoutError
from ..broker.factory import get_broker, require_kill_switch, require_live_allowed
from ..data.quality import adjacent, session_hours
from ..db import (
    OpsRun,
    OpsTarget,
    OpsTicket,
    PaperSession,
    User,
    require_session_storage,
)
from ..marketdata.base import MarketDataError
from ..marketdata.factory import get_adapter
from ..portfolio_risk import policies
from ..risk import RiskConfig
from ..web import json_safe
from . import daily, reconcile
from .reconcile import Conflict

WINDOW = (time(9, 20), time(9, 30))


def _truthy(name):
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes")


def executable_quote(symbol, meta):
    provider = meta.get("resolved_broker") or meta.get("broker")
    if provider not in ("kite", "angel"):
        raise ValueError("A primary broker quote is required")
    quote = get_adapter(provider).get_quote(symbol)
    last = float(quote.get("last") or quote.get("close") or 0)
    high = float(quote.get("high") or last)
    low = float(quote.get("low") or last)
    if not math.isfinite(last) or last <= 0:
        raise ValueError("Fresh executable quote unavailable")
    if not (math.isfinite(high) and math.isfinite(low) and 0 < low <= last <= high) or high == low or quote.get("locked") or quote.get("circuit"):
        raise ValueError("Locked quote")
    upper, lower = quote.get("upper_circuit"), quote.get("lower_circuit")
    if (not upper or not lower or not math.isfinite(float(upper))
            or not 0 < float(lower) < last < float(upper)):
        raise ValueError("Locked or missing circuit bounds")
    volume = quote.get("volume")
    if not volume or not math.isfinite(float(volume)) or float(volume) <= 0:
        raise ValueError("Insufficient liquidity")
    stamp = quote.get("date") or quote.get("timestamp")
    if not stamp:
        raise ValueError("Fresh executable quote unavailable")
    quoted = pd.Timestamp(stamp)
    quoted = (
        quoted.tz_localize("Asia/Kolkata")
        if quoted.tzinfo is None
        else quoted.tz_convert("Asia/Kolkata")
    )
    clock = daily.now()
    if quoted.date() != clock.date() or abs(clock - quoted) > pd.Timedelta(minutes=1):
        raise ValueError("Fresh executable quote unavailable")
    return {**quote, "last": last, "protected_price": float(upper)}


def _window(clock):
    day = clock.date()
    hours = session_hours(day)
    if hours is None or hours[0] != time(9, 15):
        raise ValueError("Outside the NSE regular session")
    if not WINDOW[0] <= clock.time() < WINDOW[1]:
        raise ValueError("Tickets expire outside 09:20–09:30 IST")
    return day


def _armed(target, clock):
    until = target.armed_until if target else None
    if until is None:
        return False
    stamp = pd.Timestamp(until)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("UTC").tz_convert(clock.tz)
    return clock <= stamp


def _ticket(db, uid, run_id):
    plan = daily.describe(db, uid, run_id)
    ticket = (
        db.query(OpsTicket).filter_by(run_id=run_id, user_id=uid).first()
    )
    if not ticket or not plan["ticket"]:
        raise LookupError
    return plan, ticket, plan["ticket"]["intent"]


def _eligible_session(row, intent):
    meta = row.meta()
    spec = json.loads(row.spec_json)
    if paper._execution_mode(meta) != "live" or not intent.get("live"):
        raise ValueError("Only live tickets can execute")
    paper.require_live_sizing(spec, meta)
    paper.require_live_market(meta)
    broker = paper._broker_id(meta)
    if (spec["universe"]["symbols"] != [intent.get("symbol")]
            or bind_account(row.user_id, broker) != (broker, meta.get("account_key"))
            or not meta.get("account_key")):
        raise ValueError("Ticket instrument or broker account does not match the strategy owner")
    pending = meta.get("pending_order")
    if (
        row.status != "active"
        or "portfolio_config" in meta
        or meta.get("execution_session") == "intraday_open_close"
        or (meta.get("timeframe") or spec.get("universe", {}).get("timeframe", "1d")) != "1d"
    ):
        raise ValueError("Session is not eligible for ticket execution")
    if hashlib.sha256(row.spec_json.encode()).hexdigest() != intent["spec_hash"]:
        raise Conflict("Expired ticket or changed session")
    consumed = pending and meta.get("last_acted_bar") == intent.get("bar")
    if (
        intent.get("session_id") != row.id
        or intent.get("symbol") != (meta.get("symbol") or spec["universe"]["symbols"][0])
        or intent.get("account") != meta.get("account_key")
        or not (consumed or paper._bar_after(intent.get("bar"), meta.get("last_acted_bar")))
    ):
        raise Conflict("Changed or stale ticket")
    return meta, spec


def _limits_match(db, user, row, intent):
    current = {
        scope: policies.settings(db, user.id, scope, key)["version"]
        for scope, key in (("account", 0), ("session", row.id))
    }
    if current != intent.get("limits"):
        raise Conflict("Changed limits")
    return current


def _quantity(row, spec, intent, quote):
    decision = intent["decision"]
    frozen = min(
        int(decision["quantity"]),
        int(intent["max_quantity"]),
    )
    side = intent.get("side") or decision.get("side")
    if side not in ("BUY", "SELL"):
        action = decision.get("action")
        side = "BUY" if action == "BUY" else "SELL" if action in ("SELL", "STOP") else None
    if frozen <= 0 or side not in ("BUY", "SELL"):
        raise ValueError("Ticket has no executable quantity")
    if side == "SELL":
        held = json.loads(row.position_json) or {}
        return side, min(frozen, int(held.get("shares") or 0))
    risk = RiskConfig.from_spec(spec)
    affordable = paper.cap_live_buy_quantity(
        requested=frozen,
        cash=row.cash,
        price=quote["protected_price"],
        commission=row.commission,
        risk=risk,
        approved=frozen,
    )
    return side, affordable


def _finish(db, run_id, uid, lease, status, detail):
    run = (
        db.query(OpsRun)
        .filter_by(id=run_id, user_id=uid, lease=lease)
        .with_for_update()
        .first()
    )
    if not run:
        raise Conflict("Lost execution lease")
    run.status, run.lease, run.expires_at = status, None, None
    run.detail_json = json.dumps(json_safe(detail), allow_nan=False)
    if status != "retry":
        run.finished_at = daily._utc()
    db.commit()


def arm(db, user, data):
    if not isinstance(data, dict) or set(data) - {"session_id", "until", "confirm_live", "armed"}:
        raise ValueError("Expected session, until and confirm_live")
    if data.get("confirm_live") is not True:
        raise ValueError("Live execution requires confirm_live=true (JSON boolean).")
    require_live_allowed(execution_mode="live", confirm_live=True, user=user)
    require_session_storage(db, live=True)
    row = reconcile.owned(db, user.id, data.get("session_id"))
    if paper._execution_mode(row.meta()) != "live":
        raise ValueError("Only live sessions can be armed")
    target = db.query(OpsTarget).filter_by(user_id=user.id, session_id=row.id).first()
    if not target:
        target = OpsTarget(user_id=user.id, session_id=row.id, mode="semi")
        db.add(target)
        db.flush()
    if data.get("armed") is False:
        target.armed_until = None
        db.commit()
        return {"armed_until": None, "session_id": row.id}
    enforce(db, user, row)
    clock = daily.now()
    latest = pd.Timestamp(datetime.combine(adjacent(clock.date(), 1), WINDOW[1]), tz=clock.tz)
    if data.get("until") in (None, ""):
        until = latest
    else:
        until = pd.Timestamp(data.get("until"))
        if until.tzinfo is None:
            until = until.tz_localize(clock.tz)
        else:
            until = until.tz_convert(clock.tz)
    if until <= clock or until > latest:
        raise ValueError("Auto-arming must expire by the next execution window")
    target.armed_until = until.tz_convert("UTC").tz_localize(None).to_pydatetime()
    db.commit()
    return {"armed_until": until.isoformat(), "session_id": row.id}


@limits.bounded
def execute(db, user, run_id, data=None, *, cron=False):
    data = data or {}
    if not cron:
        if not isinstance(data, dict) or set(data) - {"confirm_live"}:
            raise ValueError("Ticket terms are immutable")
        if data.get("confirm_live") is not True:
            raise ValueError("Live execution requires confirm_live=true (JSON boolean).")
    uid = user.id
    policies.lock_owner(db, uid)
    plan, ticket, intent = _ticket(db, uid, run_id)
    row = reconcile.owned(db, uid, plan["session_id"])
    target = db.query(OpsTarget).filter_by(user_id=uid, session_id=row.id).first()
    clock = daily.now()
    day = _window(clock)
    if intent.get("next_session") != day.isoformat():
        raise Conflict("Stale approval")
    approved = ticket.status == "approved"
    auto = ticket.status == "proposed" and _armed(target, clock)
    if ticket.status in ("executed", "blocked", "expired"):
        existing = (
            db.query(OpsRun)
            .filter_by(user_id=uid, target_id=target.id, session_date=day.isoformat(), phase="execute")
            .first()
            if target
            else None
        )
        if existing and existing.finished_at:
            db.commit()
            return {"run": daily.describe(db, uid, run_id), "execution": json.loads(existing.detail_json)}
        raise Conflict("Ticket already decided")
    if not approved and not auto:
        raise Conflict("Approval or time-limited auto-arming required")
    if not intent.get("live"):
        raise ValueError("Paper tickets stay simulated")
    require_session_storage(db, live=True)
    require_live_allowed(
        execution_mode="live", confirm_live=row.meta().get("confirm_live"), user=user
    )
    if not _truthy("BROKER_STATIC_EGRESS"):
        raise ValueError("Static egress is required for ticket execution")
    meta, spec = _eligible_session(row, intent)
    _limits_match(db, user, row, intent)
    if not meta.get("pending_order"):
        enforce(db, user, row)
    if not target:
        raise Conflict("Missing daily target")
    key = {
        "user_id": uid,
        "target_id": target.id,
        "session_date": day.isoformat(),
        "phase": "execute",
    }
    claim = db.query(OpsRun).filter_by(**key).with_for_update().first()
    if claim and claim.finished_at and claim.status == "complete":
        db.commit()
        return {"run": daily.describe(db, uid, run_id), "execution": json.loads(claim.detail_json)}
    if claim and claim.lease and claim.expires_at > daily._utc():
        raise Conflict("Ticket execution in progress")
    if not claim:
        claim = OpsRun(**key, status="running", steps_json="[]", detail_json="{}")
        db.add(claim)
    lease = uuid4().hex
    claim.status, claim.lease = "running", lease
    claim.expires_at = daily._utc() + timedelta(seconds=90)
    db.flush()
    run_id_exec = claim.id
    db.commit()
    try:
        recovering = bool(meta.get("pending_order"))
        status = reconcile.reconcile(db, user, row)
        db.refresh(row)
        if recovering and not row.meta().get("pending_order"):
            # Reconciliation consumed the intent. Never turn a retry into a new send.
            last = row.meta().get("last_order") or {}
            detail = {"reconciled": True, "pending": False, "resubmitted": False,
                      "broker_status": last.get("status"), "filled_quantity": last.get("filled_quantity")}
            ticket.status = "executed" if last.get("filled_quantity") else "blocked"
            _finish(db, run_id_exec, uid, lease, "complete", detail)
            return {"run": daily.describe(db, uid, run_id), "execution": detail}
        _eligible_session(row, intent)
        _limits_match(db, user, row, intent)
        if not status["matched"] or (status.get("pending") and not recovering):
            raise ValueError("Review reconciliation or outstanding orders")
        adapter = get_broker(paper._broker_id(meta))
        market = adapter.market_status()
        if market.get("ok") is not True or market.get("open") is not True:
            raise ValueError("Broker market unavailable")
        if adapter.supports_market_protection is not True:
            raise ValueError("No supported protected market order form")
        rate = fee_card(paper._broker_id(meta), day)
        if not rate or rate > row.commission:
            raise ValueError("Current verified CNC fee coverage required")
        if not _truthy("BROKER_API_POLICY_VERIFIED"):
            raise ValueError("Operator review of broker API requirements is missing")
        quote = executable_quote(intent["symbol"], meta)
        side, quantity = _quantity(row, spec, intent, quote)
        if quantity <= 0 and not recovering:
            raise ValueError("Execution-time checks blocked the frozen quantity")
        require_kill_switch()
        simulated_open = quote.get("open") or quote["last"]
        outcome = paper.execute_frozen_intent(
            db,
            row,
            symbol=intent["symbol"],
            side=side,
            action=intent["decision"].get("action") or side,
            quantity=max(quantity, 1) if recovering else quantity,
            price=quote["protected_price"] if side == "BUY" else quote["last"],
            decision={
                **{k: intent[k] for k in ("cash", "position", "peak", "observations")},
                "atr": intent["decision"].get("atr"),
                "forecast": intent["decision"].get("forecast"),
                "ticket_run": plan["id"],
                "frozen_quantity": intent["decision"]["quantity"],
                "quote": quote["last"],
                "stop_distance": intent["decision"].get("stop_distance"),
                "atr_stop_mult": intent["decision"].get("atr_stop_mult"),
                "atr_period": intent["decision"].get("atr_period"),
                "decision_price": intent["decision"].get("decision_price"),
                "decision_bar": intent["decision"].get("decision_bar"),
            },
            bar_key=intent.get("bar"),
            bar_index=intent["decision"].get("decision_bar"),
        )
        broker_result = outcome.get("broker")
        if not isinstance(broker_result, dict):
            broker_result = row.meta().get("last_order") or {}
        fill = broker_result.get("average_price")
        detail = {
            "quantity": quantity,
            "frozen_quantity": intent["decision"]["quantity"],
            "quote": quote["last"],
            "simulated_open": simulated_open,
            "fill": fill,
            "difference": None if fill is None else float(fill) - float(simulated_open),
            "broker_status": broker_result.get("status"),
            "filled_quantity": broker_result.get("filled_quantity"),
            "pending": bool(outcome.get("pending_order")),
        }
        ticket = db.query(OpsTicket).filter_by(run_id=plan["id"], user_id=uid).first()
        ticket.status = ("approved" if detail["pending"] else
                         "executed" if detail["filled_quantity"] else "blocked")
        _finish(db, run_id_exec, uid, lease, "complete", detail)
        return {"run": daily.describe(db, uid, plan["id"]), "execution": detail}
    except (
        MarketDataError,
        BrokerError,
        RequestException,
        TimeoutError,
        paper.StepLeaseLost,
        limits.ProviderUnavailable,
        Conflict,
        BrokerTimeoutError,
    ) as exc:
        db.rollback()
        retry = isinstance(exc, (paper.StepLeaseLost, limits.ProviderUnavailable, BrokerTimeoutError))
        _finish(
            db,
            run_id_exec,
            uid,
            lease,
            "retry" if retry else "blocked",
            {"reason": str(exc) if not retry else "Session busy or unavailable; retry"},
        )
        if retry:
            raise limits.ProviderUnavailable("Session busy or unavailable; retry") from exc
        raise
    except (ValueError, limits.InsufficientData) as exc:
        db.rollback()
        ticket = db.query(OpsTicket).filter_by(run_id=plan["id"], user_id=uid).first()
        if ticket and ticket.status in ("approved", "proposed"):
            ticket.status = "blocked"
            db.commit()
        _finish(db, run_id_exec, uid, lease, "blocked", {"reason": str(exc)})
        raise


@limits.bounded
def scheduled(db):
    if not _truthy("OPS_EXECUTE_CRON") or not _truthy("BROKER_STATIC_EGRESS"):
        return {"processed": 0, "skipped": True}
    clock = daily.now()
    try:
        day = _window(clock)
    except ValueError:
        return {"processed": 0}
    tickets = (
        db.query(OpsTicket, OpsRun, OpsTarget, PaperSession)
        .join(OpsRun, OpsRun.id == OpsTicket.run_id)
        .join(OpsTarget, OpsTarget.id == OpsRun.target_id)
        .join(PaperSession, PaperSession.id == OpsTarget.session_id)
        .filter(
            OpsTicket.status.in_(("approved", "proposed")),
            PaperSession.status == "active",
            PaperSession.user_id == OpsTicket.user_id,
        )
    )
    processed = deferred = 0
    for ticket, run, target, session in tickets.limit(100).all():
        if limits.remaining() < 2:
            break
        intent = json.loads(ticket.intent_json)
        if intent.get("next_session") != day.isoformat() or not intent.get("live"):
            continue
        if ticket.status == "proposed" and not _armed(target, clock):
            continue
        try:
            result = execute(db, db.get(User, ticket.user_id), run.id, cron=True)
            processed += int("execution" in result)
        except (ValueError, limits.LimitExceeded, limits.ProviderUnavailable, Conflict):
            db.rollback()
            deferred += 1
    return {"processed": processed, "deferred": deferred}
