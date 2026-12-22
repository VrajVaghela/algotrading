"""Reconcile a dedicated broker account, never a single strategy's notional alone."""

import json
import math
import os
from collections import Counter

from requests import RequestException

from .. import limits, paper
from ..broker.base import BrokerError
from ..broker.factory import (
    credentials_present,
    get_broker,
    require_live_user,
    user_authorized_for_live,
)
from ..db import PaperSession
from ..portfolio_risk.policies import live_symbol, lock_owner
from . import audit


class Conflict(ValueError):
    status = 409


def owned(db, uid, session_id):
    if type(session_id) is not int or not 0 < session_id < 2**63:
        raise ValueError("Expected session ID")
    row = db.query(PaperSession).filter_by(user_id=uid, id=session_id).first()
    if not row:
        raise LookupError("Session not found")
    return row


def health(user):
    result = {}
    for name in ("kite", "angel"):
        if not user_authorized_for_live(user) or os.getenv(f"{name.upper()}_OWNER_ID") != str(user.id):
            continue
        result[name] = {"ok": False, "configured": credentials_present(name)}
        if not result[name]["configured"]:
            continue
        try:
            adapter = get_broker(name)
            require_profile(adapter, audit.account_key(name))
            result[name].update(ok=True, supports_cancel=adapter.supports_cancel is True)
        except BrokerError:
            pass
    return {"brokers": result}


def require_profile(adapter, key):
    try:
        identity = adapter.account_id()
        if not key or not identity or audit.account_key(adapter.name, identity) != key:
            raise BrokerError("Account mismatch")
    except (BrokerError, RequestException, KeyError, ValueError, TypeError, TimeoutError) as exc:
        raise BrokerError("Broker account identity unavailable") from exc


def _snapshot(adapter, session, meta):
    broker = paper._broker_id(meta)
    key = meta.get("account_key")
    if (
        not key
        or broker != adapter.name
        or os.getenv(f"{broker.upper()}_OWNER_ID") != str(session.user_id)
        or audit.account_key(broker) != key
        or meta.get("authorized_user_id") != session.user_id
    ):
        raise BrokerError("Missing broker account binding")
    try:
        snapshot = adapter.snapshot()
        if (
            not snapshot.account_id
            or audit.account_key(broker, snapshot.account_id) != key
            or not math.isfinite(snapshot.cash)
            or not isinstance(snapshot.orders, list)
        ):
            raise BrokerError("Invalid account snapshot")
        return snapshot
    except (
        RequestException,
        TimeoutError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
        BrokerError,
    ) as exc:
        raise BrokerError("Broker account snapshot unavailable or mismatched") from exc


def compare(db, session, snapshot, *, skip_reservation=False):
    """The oldest bound session defines opening cash. Add all session deltas once."""
    meta = session.meta()
    broker = paper._broker_id(meta)
    ledger = Counter()
    actual = Counter(snapshot.settled)
    actual.update(snapshot.unsettled)
    actual.update(snapshot.positions)
    available = Counter(snapshot.settled)
    for symbol, qty in snapshot.positions.items():
        available[symbol] += min(qty, 0)
    pending = {}
    issues = set()
    cash = None
    reserved = 0.0
    rows = db.query(PaperSession).filter_by(user_id=session.user_id).order_by(PaperSession.id)
    for row in rows.populate_existing():
        other = row.meta()
        if other.get("execution_mode") != "live" or paper._broker_id(other) != broker:
            continue
        if other.get("account_key") != meta.get("account_key"):
            issues.add("account_binding")
            continue
        if cash is None:
            cash = row.initial_capital
        cash += row.cash - row.initial_capital
        symbol = live_symbol(other["symbol"])
        held = json.loads(row.position_json) or {}
        ledger[symbol] += held.get("shares", 0)
        intent = other.get("pending_order")
        if not intent or (skip_reservation and row.id == session.id):
            continue
        id_ = intent.get("order_id")
        if not id_ or id_ in pending:
            issues.add("unresolved_intent")
            continue
        pending[id_] = intent
        remaining = intent["quantity"] - intent.get("settled_quantity", 0)
        if intent["side"] == "SELL":
            available[symbol] -= remaining
        elif not intent.get("reservation"):
            issues.add("missing_reservation")
        else:
            order = intent["reservation"]
            reserved += remaining * order["price"] + order["cost"]
    if cash is None or not math.isclose(snapshot.cash, cash, abs_tol=0.01, rel_tol=0):
        issues.add("cash")
    if ledger != actual:
        issues.add("positions")
    open_ids = set()
    for result in snapshot.orders:
        if result.is_terminal():
            continue
        intent = pending.get(result.order_id)
        if (
            not intent
            or result.order_id in open_ids
            or result.status not in ("open", "partial", "placed")
            or not paper.order_matches_intent(result, intent)
            or result.filled_quantity != intent.get("settled_quantity", 0)
        ):
            issues.add("orders")
        open_ids.add(result.order_id)
    if open_ids != pending.keys():
        issues.add("orders")
    return {
        "matched": not issues,
        "issues": sorted(issues),
        "cash": snapshot.cash,
        "expected_cash": cash,
        "available_cash": snapshot.cash - reserved,
        "positions": dict(actual),
        "expected_positions": dict(ledger),
        "settled": dict(available),
        "unsettled": snapshot.unsettled,
        "pending": sorted(pending),
    }


def require_account(db, session, meta, order):
    """Called under S10c's dispatch lock, with this unsent reservation excluded."""
    try:
        snapshot = _snapshot(get_broker(paper._broker_id(meta)), session, meta)
        result = compare(db, session, snapshot, skip_reservation=True)
    except (KeyError, TypeError, ValueError, OverflowError, limits.ProviderUnavailable) as exc:
        raise BrokerError("Account unavailable") from exc
    if not result["matched"]:
        raise BrokerError("Account reconciliation required: " + ", ".join(result["issues"]))
    if order["quantity"] < 0:
        if result["settled"].get(live_symbol(order["symbol"]), 0) < -order["quantity"]:
            raise BrokerError("Insufficient settled inventory")
    elif order["quantity"] * order["price"] + order["cost"] > result["available_cash"]:
        raise BrokerError("Insufficient reconciled cash")
    return result


def _refresh_pending(db, row):
    db.refresh(row)
    if row.meta().get("pending_order"):
        if row.status == "stopped":
            paper.reconcile_stopped_session(db, row)
        else:
            paper.step_paper_session(db, row, None)


@limits.bounded
def reconcile(db, user, row):
    from .divergence import report

    meta = row.meta()
    if paper._execution_mode(meta) != "live":
        db.refresh(row, with_for_update=True)
        if row.step_lease:
            raise Conflict("Session is busy; reconcile again")
        meta = row.meta()
        try:
            result = report(db, row)
        except limits.InsufficientData:
            result = {"matched": False, "issues": ["missing_history"], "history": [], "fills": []}
        meta["reconciliation_required"] = not result["matched"]
        row.meta_json = json.dumps(meta)
        db.commit()
        return result
    require_live_user(user)
    paper._require_live_session(db, user.id, meta, reconcile=True)
    _refresh_pending(db, row)
    lock_owner(db, user.id)
    snapshot = _snapshot(get_broker(paper._broker_id(meta)), row, meta)
    return compare(db, row, snapshot)


@limits.bounded
def cancel(db, user, row, order_id):
    """Reserve one explicit cancellation. Only broker lookup can settle it."""
    require_live_user(user)
    lock_owner(db, user.id)
    db.refresh(row, with_for_update=True)
    meta = row.meta()
    intent = meta.get("pending_order")
    if (
        paper._execution_mode(meta) != "live"
        or row.step_lease
        or not intent
        or intent.get("order_id") != order_id
        or intent.get("cancel_requested")
    ):
        raise Conflict("No cancellable order; reconcile first")
    paper._require_live_session(db, user.id, meta, reconcile=True)
    adapter = get_broker(paper._broker_id(meta))
    if adapter.supports_cancel is not True:
        raise ValueError("Broker does not support cancellation")
    if os.getenv(f"{adapter.name.upper()}_OWNER_ID") != str(user.id):
        raise BrokerError("Missing account binding")
    require_profile(adapter, meta.get("account_key"))
    current = adapter.get_order(order_id)
    tag = current.raw.get("tag") or current.raw.get("ordertag")
    if not tag or tag != intent.get("tag") or not paper.order_matches_intent(current, intent):
        raise Conflict("Order identity mismatch")
    if not current.is_terminal():
        intent["cancel_requested"] = True
        audit.live(db, row, meta, intent, "cancel_requested")
        row.meta_json = json.dumps(meta)
        db.commit()
        try:
            adapter.cancel_order(order_id)
        except (RequestException, TimeoutError, BrokerError):
            # Never retry the mutation automatically. Lookup may already show a fill.
            pass
    report = reconcile(db, user, row)
    report["cancel_pending"] = bool(row.meta().get("pending_order"))
    return report
