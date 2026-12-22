"""Append transitions in the same transaction as the fenced book update."""

import hashlib
import json
import os

from ..db import OrderAudit
from ..limits import MAX_PANEL_BARS
from ..web import json_safe


def account_key(broker, account_id=None):
    account = account_id or os.getenv(f"{broker.upper()}_ACCOUNT_ID")
    if not account:
        return None
    return hashlib.sha256(f"{broker}:{account}".encode()).hexdigest()


def live(db, session, meta, pending, status, *, fill=None, detail=None):
    tag = pending.get("intent_id") or pending.get("tag")
    identity = {
        "user_id": session.user_id,
        "account": meta.get("account_key") or f"unbound:{session.id}",
        "intent_id": tag or f"legacy:{session.id}:{pending['order_id']}",
        "transition": f"{status}:{pending.get('settled_quantity', 0)}",
    }
    if db.query(OrderAudit.id).filter_by(**identity).first():
        return
    db.add(
        OrderAudit(
            **identity,
            session_id=session.id,
            portfolio_id=session.portfolio_id,
            mode="live",
            broker=pending.get("broker") or meta.get("broker"),
            symbol=pending.get("symbol") or meta["symbol"],
            side=pending["side"],
            qty=pending["quantity"],
            intended_price=pending.get("reservation", {}).get("price"),
            fill_price=fill["close"] if fill else None,
            filled_delta=fill["quantity"] if fill else 0,
            order_id=pending.get("order_id"),
            status=status,
            message=pending.get("action"),
            detail_json=json.dumps(json_safe({"bar": pending.get("bar_key"), **(detail or {})})),
        )
    )


def paper_fills(db, session, values):
    if "fills_json" not in values:
        return
    meta = session.meta()
    if meta.get("execution_mode") == "live":
        return
    start = len(json.loads(session.fills_json))
    spec = json.loads(session.spec_json)
    symbol = meta.get("symbol") or spec["universe"]["symbols"][0]

    def key(name, item):
        return hashlib.sha256(f"{name}:{item['decision_date']}".encode()).hexdigest()

    for point in json.loads(values["equity_json"]):
        if point.get("bar_index", -1) < session.bar_index or not point.get("pending_intent"):
            continue
        queued = point["pending_intent"]
        intents = queued if "portfolio_config" in meta else {symbol: queued}
        for name, intent in intents.items():
            if intent.get("decision_bar") != point["bar_index"]:
                continue
            delta = intent.get("target", 0) - point.get("positions", {}).get(name, 0)
            quantity = intent.get("quantity", abs(delta))
            if not quantity:
                continue
            db.add(
                OrderAudit(
                    user_id=session.user_id,
                    session_id=session.id,
                    portfolio_id=session.portfolio_id,
                    mode="paper",
                    account=f"paper:{session.id}",
                    symbol=name,
                    side=intent.get("action", "BUY" if delta > 0 else "SELL"),
                    qty=quantity,
                    intended_price=intent.get("decision_price", point.get("marks", {}).get(name)),
                    intent_id=key(name, intent),
                    transition="queued",
                    status="queued",
                    message=intent.get("reason"),
                    detail_json=json.dumps({"bar": intent["decision_date"]}),
                )
            )

    for i, fill in enumerate(json.loads(values["fills_json"])[start:], start):
        name = fill.get("symbol", symbol)
        db.add(
            OrderAudit(
                user_id=session.user_id,
                session_id=session.id,
                portfolio_id=session.portfolio_id,
                mode="paper",
                account=f"paper:{session.id}",
                symbol=name,
                side=fill["action"],
                qty=fill["quantity"],
                filled_delta=fill["quantity"],
                intended_price=fill.get("decision_price", fill.get("mid", fill.get("close"))),
                fill_price=fill["price"],
                intent_id=key(name, fill) if fill.get("decision_date") else f"simulation:{i}",
                transition=f"filled:{i}",
                status="filled",
                message=fill.get("reason"),
                detail_json=json.dumps(
                    {"bar": fill.get("decision_date"), "date": fill["date"], "costs": fill["costs"]}
                ),
            )
        )


def policy_change(meta, gate, start):
    versions = meta.setdefault("audit_limits", [])
    current = gate.policy if gate else None
    if not versions or versions[-1]["policy"] != current:
        versions.append({"start": start, "policy": current})


def observations(frame):
    columns = ["date", "open", "high", "low", "close", "volume", "tradable"]
    return json_safe(frame[[c for c in columns if c in frame]].to_dict("records"))


def capture(meta, frame, start, end):
    """Keep the consumed prefix, never tomorrow's tail or a revised earlier price."""
    previous = meta.setdefault("audit_observations", [])
    if meta.get("audit_incomplete"):
        return
    if end > MAX_PANEL_BARS or len(previous) != start:
        meta["audit_incomplete"] = True
        return
    current = observations(frame.iloc[:end])
    if current[:start] != previous:
        meta["audit_revised"] = True
    previous.extend(current[start:])
