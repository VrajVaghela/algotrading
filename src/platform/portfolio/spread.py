"""Single spread sleeve over the shared signed cash book."""

import math

import numpy as np

from ..forecast.engine import round_block, trade_delta
from ..sizing import daily_cash_vol_target
from ..strategies.spreads import observations, sensitivities, signal
from .grouped import AtomicGroup, exact_batch


def drift(quantities, ideal, prices):
    """Absolute hedge error / intended gross; a dropped or flipped leg always fails."""
    if any(q * x <= 0 for q, x in zip(quantities, ideal)):
        return math.inf
    return np.abs((quantities - ideal) * prices).sum() / np.abs(ideal * prices).sum()


class Spread(AtomicGroup):
    source = "pair_spread"
    warning = "Spread: simulated borrow, daily hedge fits; no financing or borrow availability model"
    tolerance = 0.05

    def __init__(self, panel, config, rule):
        self.params = rule.get("params", {})
        self.names = config.spec["universe"]["symbols"]  # Response first, not ledger order.
        self.kalman = self.params.get("method") == "kalman"
        self.transform = self.params.get("transform", "price")
        prices = panel.close.where(panel.tradable)[self.names].to_numpy(copy=True)
        for i, ts in enumerate(panel.index):
            if not config.review(ts.date()) or not all(
                config.active(s, ts.date().isoformat()) for s in self.names
            ):
                prices[i] = np.nan
        self.rows = observations(prices, self.params)

    def within_tolerance(self, book, eligible):
        pending = book.state["pending"]
        prices = np.array([book.marks[s] for s in self.names])
        units = pending[self.names[0]]["units"]
        vector = [pending[s]["coefficient"] for s in self.names]
        ideal = units * sensitivities(self.transform, vector, prices)
        return drift([eligible[s] for s in self.names], ideal, prices) <= self.tolerance

    def executable(self, book, eligible, date, leverage):
        pending = book.state["pending"]
        orders = super().executable(book, eligible, date, leverage)
        if self.fill_status == "filled":
            units = pending[self.names[0]]["units"]
            if not book.state.get("units"):
                book.state["entry_bar"] = book.state["bar_index"]
            book.state["units"] = units
            if not units:
                book.state.pop("entry_bar", None)
                book.state.pop("spread_exit", None)
        return orders

    def decide(self, replay, i, valid, capital, review):
        book = replay.book
        state = book.state
        row = self.rows[i]
        ts = replay.panel.index[i]
        prices = np.array([book.marks[s] for s in self.names])
        hedge, z = row["hedge"], row["z"]
        units = state.get("units", 0.0)
        target_units = units
        old = np.array([book.positions[s] for s in self.names])
        target = old
        forecast = desired = error = None
        reason = "warming_up"
        if units and review:
            exits = [replay._exit(s, ts, 0.0) for s in self.names if s in valid]
            stop = next((r for r in exits if r), None)
            if i - state["entry_bar"] + 1 >= self.params.get("max_hold", math.inf):
                stop = stop or "expiry"
            if stop:
                state["spread_exit"] = stop
        if not review or len(valid) != len(self.names):
            reason = "ineligible"
        elif state.get("spread_exit") or state["halted"] or capital <= 0:
            reason = state.get("spread_exit", "forced_flat")
            forecast = 0
        elif row["ready"]:
            forecast = signal(units, z, self.kalman)
            reason = "exit" if units and not forecast else "flat"
        elif units:
            # A lost fit must not turn into an unbounded, unmanaged open position.
            reason = "invalid_fit"
            forecast = 0

        if forecast == 0:
            target_units = 0.0
            target = np.zeros_like(old)
            if units:
                state["spread_exit"] = reason
        elif forecast:
            daily = daily_cash_vol_target(capital, replay.risk.target_annual_vol)
            desired = forecast * daily / (10 * row["unit_vol"])
            # Leave space for fees and rounding; reprice exactly again at the fill.
            cap = 0.98 * book.equity() * replay.risk.max_leverage / np.abs(hedge * prices).sum()
            target_units = float(np.clip(desired, -cap, cap))
            reason = "rebalance"
            if abs(units) <= cap and not trade_delta(target_units, units, replay.execution["inertia"]):
                target_units = units
                reason = "inertia"
            ideal = target_units * hedge
            if target_units == units and drift(old, ideal, prices) <= self.tolerance:
                target = old
            else:
                target = np.array([round_block(v) for v in ideal])
                reason = "hedge_drift" if reason == "inertia" else reason
            error = drift(target, ideal, prices)
            if error > self.tolerance:
                target = old
                reason = "rounding_rejected"

        if not np.array_equal(target, old):
            targets = {s: int(q) for s, q in zip(self.names, target)}
            if exact_batch(book, targets, ts.isoformat(), replay.risk.max_leverage) is None:
                reason = "cash_or_leverage"
                target = old
            else:
                for j, s in enumerate(self.names):
                    h = float(hedge[j]) if hedge is not None else 0.0
                    state["pending"][s] = {
                        "decision_date": ts.isoformat(),
                        "decision_bar": i,
                        "target": targets[s],
                        "reason": reason,
                        "product": replay.execution["product"],
                        "units": target_units,
                        "coefficient": h * prices[j] if self.transform == "log" else h,
                    }
        gross = np.abs(target * prices).sum()
        return {
            s: {
                "position": old[j],
                "target": target[j],
                "requested": target[j],
                "delta": target[j] - old[j],
                "weight": target[j] * prices[j] / gross if gross else 0.0,
                "price": prices[j],
                "reason": reason,
                "fill_status": self.fill_status if review else None,
                "hedge": hedge[j] if hedge is not None else None,
                "hedge_error": error,
                "units": units,
                "desired_units": desired,
                "forecast": forecast,
                "z": z,
                "unit_vol": row["unit_vol"],
                "unit_pnl": row["unit_pnl"],
            }
            for j, s in enumerate(self.names)
        }
