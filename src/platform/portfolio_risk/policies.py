"""Owner-scoped versioned limits. Serialize changes and reservations on the same owner."""

import json

from sqlalchemy import update

from ..db import PaperSession, Portfolio, RiskEvent, RiskLimit, User
from ..marketdata.symbols import split_exchange_symbol
from ..web import json_safe
from .limits import LIVE, PRESET, Gate, tighten, validate


def lock_owner(db, uid):
    if db.get_bind().dialect.name == "sqlite":
        # SQLite ignores FOR UPDATE. Acquire its writer lock before reading the snapshot.
        db.execute(update(User).where(User.id == uid).values(id=User.id))
    elif not db.query(User.id).filter_by(id=uid).with_for_update().first():
        raise ValueError("Missing account")


def lookup(db, uid, scope, scope_id):
    return (
        db.query(RiskLimit)
        .populate_existing()
        .filter_by(user_id=uid, scope=scope, scope_id=scope_id)
        .first()
    )


def resolve(db, uid, session=None, *, portfolio_id=None, live=False, custom=None):
    account = lookup(db, uid, "account", 0)
    limits = {**PRESET, **(validate(json.loads(account.limits_json)) if account else {})}
    if live and not LIVE.issubset(limits):
        raise ValueError(
            "Live requires explicit account order_notional, daily_orders, drawdown and max_symbols"
        )
    enabled = bool(account or custom)
    if custom is not None:
        limits = tighten(limits, custom) if account else {**PRESET, **validate(custom)}
    if session:
        portfolio_id = session.portfolio_id
    for scope, key in (("portfolio", portfolio_id), ("session", session.id if session else None)):
        if key and (row := lookup(db, uid, scope, key)):
            limits = tighten(limits, json.loads(row.limits_json))
            enabled = True
    return limits if enabled else None


def settings(db, uid, scope, key, change=None):
    if scope not in ("account", "portfolio", "session") or type(key) is not int or not 0 <= key < 2**63:
        raise ValueError("Invalid scope or ID")
    if change is not None:
        lock_owner(db, uid)
    parent = None
    if scope == "account":
        if key != 0:
            raise ValueError("Account ID must be zero")
    else:
        model = Portfolio if scope == "portfolio" else PaperSession
        obj = db.query(model).filter_by(id=key, user_id=uid).first()
        if not obj or getattr(obj, "deleted_at", None):
            raise LookupError("Scope not found")
        parent = resolve(db, uid, portfolio_id=getattr(obj, "portfolio_id", None)) or PRESET
    row = lookup(db, uid, scope, key)
    if change is not None:
        version = change.get("version")
        if type(version) is not int or version != (row.version if row else 0):
            raise FileExistsError("Limits changed; reload before saving")
        values = validate(change.get("limits"))
        if parent:
            tighten(parent, values, strict=True)
        if not row:
            row = RiskLimit(user_id=uid, scope=scope, scope_id=key)
            db.add(row)
        row.version = version + 1
        row.limits_json = json.dumps(values)
        db.commit()
    limits = json.loads(row.limits_json) if row else {}
    effective = tighten(parent, limits) if parent and limits else parent or {**PRESET, **limits}
    return {
        "scope": scope,
        "scope_id": key,
        "version": row.version if row else 0,
        "limits": limits,
        "effective": effective,
    }


def session_gate(db, session, meta, spec):
    lock_owner(db, session.user_id)
    limits = resolve(db, session.user_id, session, custom=spec.get("risk_limits"))
    if limits:
        return Gate(limits, session.initial_capital, meta.get("limit_state"))


def record(db, session, events):
    for event in events:
        for scope, key in (("session", session.id), ("portfolio", session.portfolio_id)):
            if key:
                db.add(
                    RiskEvent(
                        user_id=session.user_id,
                        scope=scope,
                        scope_id=key,
                        kind=event["kind"],
                        detail_json=json.dumps(json_safe({**event, "session_id": session.id})),
                    )
                )


def checkpoint(db, session, meta, gate):
    if gate:
        meta["limit_state"] = gate.state
        meta["risk_events"] = json_safe(gate.events[-20:])
        record(db, session, gate.events)


def live_symbol(symbol):
    exchange, name = split_exchange_symbol(symbol)
    return f"{exchange}:{name.removesuffix('-EQ')}"


def live_check(db, session, meta, order, date, stage):
    """Serialize the gross/cash reservation with every other session for this owner.

    The same broker capital cannot be counted again for each strategy. Use
    this session's budget, less the rest of the account's open commitments.
    """
    if stage == "intent" or db.get_bind().dialect.name != "sqlite":
        lock_owner(db, session.user_id)
    custom = json.loads(session.spec_json).get("risk_limits")
    limits = resolve(db, session.user_id, session, live=True, custom=custom)
    gate = Gate(limits, session.initial_capital, meta.get("limit_state"))
    symbol = live_symbol(order["symbol"])
    order = {**order, "symbol": symbol}
    if "symbols" in limits:
        limits["symbols"] = [live_symbol(s) for s in limits["symbols"]]
    held = json.loads(session.position_json) or {}
    quantity = held.get("shares", 0)
    cash = session.cash
    marks = {symbol: order["price"]}
    positions = {symbol: quantity}
    reserved = []
    gate.mark(date, cash + quantity * marks[symbol])
    # The durable intent already claimed one daily slot, including across a
    # crash before the broker acknowledged it. Do not count that slot twice.
    own_count = gate.state["orders"] - int(stage == "execution")
    if own_count < 0:
        raise ValueError("Missing daily order reservation")
    gate.state["orders"] = own_count
    account_loss = daily_loss = 0.0
    others = db.query(PaperSession).filter_by(user_id=session.user_id).filter(PaperSession.id != session.id)
    for other in others.populate_existing():
        details = other.meta()
        if details.get("execution_mode") != "live":
            continue
        status = details.get("limit_state", {})
        if status.get("day") == gate.state["day"]:
            gate.state["orders"] += status.get("orders", 0)
            daily_loss += max(0.0, status.get("start", other.initial_capital) - other.equity)
        account_loss += max(0.0, status.get("peak", other.initial_capital) - other.equity)
        position = json.loads(other.position_json) or {}
        if position:
            name = live_symbol(details["symbol"])
            size = position["shares"]
            marks.setdefault(name, (other.equity - other.cash) / size)
            positions[name] = positions.get(name, 0) + size
            cash -= marks[name] * size
        pending = details.get("pending_order")
        if pending and pending["side"] == "BUY":
            if "reservation" not in pending:
                gate.event("limit_block", date, stage=stage, reasons=["unknown_reservation"])
                gate.state["orders"] = own_count
                checkpoint(db, session, meta, gate)
                return False
            remaining = pending["quantity"] - pending.get("settled_quantity", 0)
            if remaining > 0:
                reserved.append(
                    {
                        **pending["reservation"],
                        "symbol": live_symbol(pending["symbol"]),
                        "quantity": remaining,
                    }
                )
    if order["quantity"] < 0 and -order["quantity"] > quantity:
        raise ValueError("Cannot exit unowned shares")
    # Apply losses from concurrent strategies without cross-subsidizing them
    # with gains. Do not fold those losses into this session's own watermark.
    shared = Gate(limits, session.initial_capital, gate.state.copy())
    shared.state["other_losses"] = {"daily_loss": daily_loss, "drawdown": account_loss}
    allowed = shared.check(stage, date, [order], positions, marks, cash, reserved)
    gate.events.extend(shared.events)
    gate.state["orders"] = own_count + int(allowed)
    checkpoint(db, session, meta, gate)
    return allowed
