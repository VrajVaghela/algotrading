"""One signed, all-or-nothing projection for simulated orders and live reservations."""

import math

import pandas as pd

from ..marketdata.base import IST
from .kelly import nonnegative

PRESET = {"gross": 1.0, "position": 0.25, "daily_loss": 0.03}
LIVE = {"order_notional", "daily_orders", "drawdown", "max_symbols"}
FIELDS = LIVE | PRESET.keys() | {"symbols"}


def validate(values):
    if not isinstance(values, dict) or not values or values.keys() - FIELDS:
        raise ValueError("Expected a nonempty object of known risk limits")
    for key, value in values.items():
        if key == "symbols":
            if (
                not isinstance(value, list)
                or not value
                or len(value) > 1000
                or any(not isinstance(s, str) or not s or s.strip().upper() != s for s in value)
                or len(set(value)) != len(value)
            ):
                raise ValueError("Supply distinct uppercase symbols")
        elif key in ("daily_orders", "max_symbols"):
            if type(value) is not int or not 0 < value <= 10**6:
                raise ValueError(f"Invalid positive count: {key}")
        elif nonnegative(value, key) <= 0 or (key in ("daily_loss", "drawdown") and value > 1):
            raise ValueError(f"Invalid risk limit: {key}")
    return values


def tighten(parent, override, *, strict=False):
    result = parent.copy()
    for key, value in validate(override).items():
        if key in parent:
            if key == "symbols":
                value = [s for s in value if s in parent[key]]
            else:
                value = min(value, parent[key])
            if strict and value != override[key]:
                raise ValueError(f"Override cannot relax {key}")
        result[key] = value
    return result


def pre_trade_check(batch, state, limits):
    """Orders carry signed quantity, current mark and all-in incremental cost.

    Never fund new risk from an outstanding sale. An exit must reduce an
    existing position without flipping it; a batch with any increase is not an exit.
    """
    holdings = state["positions"].copy()
    marks = state["marks"].copy()
    equity, cash = state["equity"], state["cash"]
    violations = []
    reducing = True
    reserved = state.get("pending", [])
    committed = {}
    available = holdings.copy()
    for index, order in enumerate([*reserved, *batch]):
        symbol = order["symbol"]
        price, qty, cost = order["price"], order["quantity"], order["cost"]
        if not all(math.isfinite(v) for v in (price, qty, cost)) or price <= 0 or cost < 0 or not qty:
            raise ValueError("Invalid order projection")
        old = holdings.get(symbol, 0)
        target = old + qty
        settled = available.get(symbol, 0)
        exit_only = settled * qty < 0 and abs(qty) <= abs(settled)
        if exit_only:
            available[symbol] = settled + qty
        elif settled * qty < 0:
            available[symbol] = 0
        if index < len(reserved):
            # No credit for proceeds, hedges or shares that have not settled.
            # In particular an unfilled BUY never makes a SELL a verified exit.
            if not exit_only:
                committed[symbol] = committed.get(symbol, 0.0) + abs(qty) * max(price, marks.get(symbol, 0))
            cash -= max(0.0, qty * price) + cost
            equity -= cost
            continue
        reducing &= exit_only
        if abs(qty) * price > limits.get("order_notional", math.inf):
            violations.append("order_notional")
        if "symbols" in limits and symbol not in limits["symbols"]:
            violations.append("symbols")
        holdings[symbol] = target
        marks[symbol] = price
        cash -= qty * price + cost
        equity -= cost
    exposure = {s: abs(q) * marks[s] for s, q in holdings.items() if q}
    for symbol, amount in committed.items():
        exposure[symbol] = exposure.get(symbol, 0.0) + amount
    if not all(math.isfinite(x) for x in [equity, cash, *exposure.values()]) or any(
        x <= 0 for x in exposure.values()
    ):
        raise ValueError("Invalid marked account")
    gross = sum(exposure.values())
    if reducing:
        violations = []
    else:
        if state.get("halted"):
            violations.append("drawdown")
        if state.get("daily_halt"):
            violations.append("daily_loss")
        if state.get("orders", 0) + len(batch) > limits.get("daily_orders", math.inf):
            violations.append("daily_orders")
        if len(exposure) > limits.get("max_symbols", math.inf):
            violations.append("max_symbols")
        if cash < -1e-8:
            violations.append("cash")
        if equity <= 0 or gross > equity * limits["gross"] + 1e-8:
            violations.append("gross")
        if any(amount > equity * limits["position"] + 1e-8 for amount in exposure.values()):
            violations.append("position")
        for key, start in (("daily_loss", state.get("start")), ("drawdown", state.get("peak"))):
            lost = state.get("other_losses", {}).get(key, 0.0)
            if start and key in limits and equity - lost <= start * (1 - limits[key]):
                violations.append(key)
    return {
        "allowed": not violations,
        "reasons": sorted(set(violations)),
        "reducing": bool(reducing),
        "gross": gross,
        "cash": cash,
        "equity": equity,
    }


class Gate:
    def __init__(self, policy, initial, checkpoint=None):
        self.policy = policy
        self.state = checkpoint or {"last": initial, "peak": initial}
        self.events = []

    def event(self, kind, date, **details):
        self.events.append({"kind": kind, "date": str(date), **details})

    def mark(self, date, equity):
        stamp = pd.Timestamp(date)
        local = stamp.tz_localize(IST) if stamp.tzinfo is None else stamp.tz_convert(IST)
        day = local.date().isoformat()
        state = self.state
        if state.get("day") != day:
            if day < state.get("day", ""):
                raise ValueError("Risk clock moved backwards")
            state.update(day=day, start=state["last"], orders=0, daily_halt=False)
        state.update(peak=max(equity, state["peak"]), last=equity)
        for key, anchor, flag in (("daily_loss", "start", "daily_halt"), ("drawdown", "peak", "halted")):
            if (
                key in self.policy
                and not state.get(flag)
                and equity <= state[anchor] * (1 - self.policy[key])
            ):
                state[flag] = True
                self.event("dd_halt", date, reason=key, equity=equity, reference=state[anchor])

    def check(self, stage, date, batch, positions, marks, cash, pending=()):
        equity = cash + sum(q * marks[s] for s, q in positions.items())
        self.mark(date, equity)
        result = pre_trade_check(
            batch,
            {
                **self.state,
                "equity": equity,
                "cash": cash,
                "marks": marks,
                "positions": positions,
                "pending": pending,
            },
            self.policy,
        )
        if not result["allowed"]:
            self.event("limit_block", date, stage=stage, batch=batch, **result)
        elif stage == "execution":
            self.state["orders"] += len(batch)
        return result["allowed"]
