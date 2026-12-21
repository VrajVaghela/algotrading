"""Versioned research scenarios, never a live fee schedule or order gateway."""

from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
import json
from pathlib import Path

import pandas as pd


PRESETS = ("india_cnc", "india_mis")
WARNING = ("Unverified research rates applied across all dates, replacing commission. "
           "MIS models charges only, not broker square-off or overnight eligibility.")


@lru_cache(maxsize=1)
def _card():
    # A missing simulation file must not prevent broker-order reconciliation.
    try:
        return json.loads(Path(__file__).with_name("india_costs.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("India research fee schedule unavailable") from exc


def _positive(value, name):
    try:
        number = Decimal(str(value))
    except ArithmeticError as exc:
        raise ValueError(f"Invalid {name}") from exc
    if not number.is_finite() or not Decimal("1e-12") <= number <= 10**12:
        raise ValueError(f"{name} must be between 1e-12 and 1e12")
    return number


def cost_sr_units(cash_per_block, daily_icv):
    """Carver ch. 12: daily instrument currency volatility per block."""
    return float(cash_per_block) / (16 * float(_positive(daily_icv, "daily_icv")))


def _money(value):
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class IndiaLedger:
    """One independent simulation account; state is persisted with the paper book."""

    def __init__(self, product, state=None):
        if product not in PRESETS:
            raise ValueError("Expected india_cnc or india_mis")
        card = _card()
        self.schedule = {k: v for k, v in card.items() if k != "products"}
        self.schedule.update(card["products"][product])
        self.rates = {k: Decimal(str(v)) for k, v in self.schedule.items() if isinstance(v, (int, float))
                      and not isinstance(v, bool)}
        self.state = state if state is not None else {
            "version": card["version"], "preset": product, "dp": {}, "partial": {}
        }
        if self.state["version"] != card["version"] or self.state["preset"] != product:
            raise ValueError("Stored fee scenario does not match this replay")

    def _fees(self, side, notional):
        r = self.rates
        brokerage = min(notional * r["brokerage_rate"], r["brokerage_cap"])
        exchange = notional * r["exchange_rate"]
        sebi = notional * r["sebi_rate"]
        return {
            "brokerage": _money(brokerage),
            "exchange": _money(exchange),
            "sebi": _money(sebi),
            "gst": _money((brokerage + exchange + sebi) * r["gst_rate"]),
            "stamp": _money(notional * r["stamp_buy"]) if side == "BUY" else Decimal(0),
            "stt": _money(notional * r["stt_" + side.lower()]),
        }

    def charge(self, side, price, qty, date, group, *, account="paper", isin="single", final=True):
        """Incremental component deltas on chronological fills of a single order."""
        if side not in ("BUY", "SELL"):
            raise ValueError("Expected BUY or SELL")
        ts = pd.Timestamp(date)
        day = (ts.tz_convert("Asia/Kolkata") if ts.tzinfo else ts).date().isoformat()
        key = json.dumps([account, isin, side, day, group])
        partial = self.state["partial"]
        prior = Decimal(partial.get(key, "0"))
        total = prior + _positive(price, "price") * _positive(qty, "qty")
        amounts = self._fees(side, total)
        if prior:
            previous = self._fees(side, prior)
            amounts = {k: v - previous[k] for k, v in amounts.items()}
        if final:
            partial.pop(key, None)
        else:
            partial[key] = str(total)
        amounts["dp"] = Decimal(0)
        if side == "SELL" and self.rates["dp_per_sell_day"]:
            security = json.dumps([account, isin])
            if self.state["dp"].get(security) != day:
                amounts["dp"] = self.rates["dp_per_sell_day"]
                self.state["dp"][security] = day
        return {k: float(v) for k, v in amounts.items()}

    def affordable(self, cash, price, qty, side):
        """Cap entry collateral including statutory fees; never grow the decision."""
        price_d = _positive(price, "price")
        _positive(qty, "qty")

        def fits(q):
            notional = Decimal(str(q)) * price_d
            return notional + sum(self._fees(side, notional).values()) <= Decimal(str(cash))

        if fits(qty):
            return qty
        low, high = 0., min(qty, cash / price)
        for _ in range(48):
            mid = (low + high) / 2
            if fits(mid):
                low = mid
            else:
                high = mid
        return low


def round_trip_cost(buy, sell, qty, product, *, slippage=0., half_spread=0.,
                    expected_order_blocks=1, daily_icv=None):
    """Per-block INR costs for two orders of the expected size, bps on buy notional."""
    ledger = IndiaLedger(product)
    qty = float(_positive(qty, "qty"))
    blocks = float(_positive(expected_order_blocks, "expected_order_blocks"))
    if blocks < 1 or not blocks.is_integer():
        raise ValueError("expected_order_blocks must be a positive integer")
    buy, sell = float(_positive(buy, "buy")), float(_positive(sell, "sell"))
    slip, spread = float(slippage), float(half_spread)
    if not (slip >= 0 and spread >= 0 and slip + spread < 1):
        raise ValueError("Expected nonnegative slippage and half-spread summing to less than one")
    sides = {}
    for side, mid, direction in (("BUY", buy, 1), ("SELL", sell, -1)):
        fill = mid * (1 + direction * (slip + spread))
        fees = ledger.charge(side, fill, qty * blocks, ledger.schedule["effective_date"], side)
        sides[side] = {k: v / blocks for k, v in fees.items()}
        sides[side].update(slippage=mid * qty * slip, half_spread=mid * qty * spread)
    breakdown = {k: v + sides["SELL"][k] for k, v in sides["BUY"].items()}
    cash = sum(breakdown.values())
    return {
        "cash": cash, "bps": cash / (buy * qty) * 10000, "sides": sides,
        "breakdown": breakdown, "schedule": ledger.schedule, "expected_order_blocks": blocks,
        "cost_sr_units": cost_sr_units(cash, daily_icv) if daily_icv is not None else None,
        "warnings": [WARNING],
    }
