"""One signed cash book; a batch is priced before it can change holdings."""

import math
from copy import deepcopy

from ..analytics.costs_india import IndiaLedger
from ..portfolio_risk.limits import PRESET, Gate


class PortfolioBook:
    def __init__(self, config, state=None):
        self.config = config
        self.names = sorted(config.instruments)
        initial = config.initial_capital
        self.state = (
            state
            if state is not None
            else {
                "cash": initial,
                "peak": initial,
                "halted": False,
                "positions": dict.fromkeys(self.names, 0),
                "marks": dict.fromkeys(self.names, 0.0),
                "basis": {},
                "pending": {},
                "bar_index": 0,
                "attribution": {
                    s: {"cash_flow": 0.0, "pnl": 0.0, "cost": 0.0, "turnover": 0.0} for s in self.names
                },
            }
        )
        self.positions = self.state["positions"]
        self.marks = self.state["marks"]
        preset = config.spec["execution"].get("cost_preset")
        self.ledger = IndiaLedger(preset, self.state.get("fees")) if preset else None
        if self.ledger:
            self.state["fees"] = self.ledger.state
        self.gate = None
        if "risk_limits" in config.spec:
            self.gate = Gate({**PRESET, **config.spec["risk_limits"]}, initial)

    def projected_orders(self, date, *orders):
        batch = []
        for changes in orders:
            for s, delta in changes.items():
                if delta:
                    _, fees = self.quote(s, delta, date)
                    batch.append(
                        {"symbol": s, "quantity": delta, "price": self.marks[s], "cost": sum(fees.values())}
                    )
        return batch

    def approved(self, stage, date, *orders, reserved=None):
        if not self.gate:
            return True
        batch = self.projected_orders(date, *orders)
        pending = self.projected_orders(date, reserved or {})
        return not batch or self.gate.check(
            stage, date, batch, self.positions, self.marks, self.state["cash"], pending
        )

    def check_intents(self, date, details):
        if not self.gate:
            return
        self.gate.mark(date, self.equity())
        pending = self.state["pending"]
        orders = {s: p["target"] - self.positions[s] for s, p in pending.items()}
        if not self.approved("intent", date, orders):
            for s in pending:
                details[s].update(target=self.positions[s], delta=0, reason="limit_block")
            pending.clear()

    def risk_detail(self, date):
        if not self.gate:
            return {}
        self.gate.mark(date, self.equity())
        start = getattr(self, "_event_index", 0)
        self._event_index = len(self.gate.events)
        return {"risk_events": self.gate.events[start:]}

    def equity(self):
        return self.state["cash"] + sum(self.positions[s] * self.marks[s] for s in self.names)

    def quote(self, s, delta, day, *, commit=False):
        price = self.marks[s]
        qty = abs(delta)
        side = "BUY" if delta > 0 else "SELL"
        execution = self.config.spec["execution"]
        impact = execution.get("close_impact" if self.positions[s] else "open_impact", self.config.slippage)
        fill = price * (1 + math.copysign(impact + self.config.half_spread, delta))
        if self.ledger:
            ledger = (
                self.ledger
                if commit
                else IndiaLedger(self.ledger.state["preset"], deepcopy(self.ledger.state))
            )
            costs = ledger.charge(side, fill, qty, day, s, isin=s)
        else:
            costs = {"commission": fill * qty * self.config.commission}
        costs.update(slippage=price * qty * impact, half_spread=price * qty * self.config.half_spread)
        return fill, costs

    def batch(self, targets, day, leverage, *, freeze=False):
        """Separate closes from new risk. Never use a later close to price an opening batch."""
        reduced = self.positions.copy()
        reductions = {}
        increases = {}
        cash = self.state["cash"]
        equity = self.equity()
        for s in sorted(targets):
            old, target = self.positions[s], targets[s]
            if old and (old * target <= 0 or abs(old) > abs(target)):
                reduced[s] = 0 if old * target <= 0 else target
                delta = reduced[s] - old
                _, fees = self.quote(s, delta, day)
                drag = sum(fees.values())
                # An uneconomic odd-lot sale (e.g. DP > proceeds) cannot borrow cash.
                if delta < 0 and cash - delta * self.marks[s] - drag < 0:
                    reduced[s] = old
                    continue
                reductions[s] = delta
                cash -= delta * self.marks[s] + drag
                equity -= drag
            if target != reduced[s]:
                increases[s] = target - reduced[s]
        if not increases or freeze:
            return reductions, {}, float(not increases)
        gross = sum(abs(qty) * self.marks[s] for s, qty in reduced.items())

        def affordable(scale):
            available = cash
            exposure = gross
            net = equity
            orders = {}
            for s, wanted in increases.items():
                delta = math.trunc(scale * wanted)
                if not delta:
                    continue
                orders[s] = delta
                _, fees = self.quote(s, delta, day)
                drag = sum(fees.values())
                available -= delta * self.marks[s] + drag
                net -= drag
                exposure += abs(delta) * self.marks[s]
            return orders if available >= 0 and exposure <= net * leverage else None

        full = affordable(1.0)
        if full is not None:
            return reductions, full, 1.0
        # Common pro-rata factor, rounded toward zero. Reprice the actual integer
        # batch including per-order and per-security fees on every trial.
        low, high, best = 0.0, 1.0, {}
        for _ in range(40):
            mid = (low + high) / 2
            trial = affordable(mid)
            if trial is None:
                high = mid
            else:
                low, best = mid, trial
        return reductions, best, low

    def fill(self, s, delta, day, intent):
        state = self.state
        old = self.positions[s]
        price, costs = self.quote(s, delta, day, commit=True)
        action = (
            ("BUY" if delta > 0 else "SHORT") if old * delta >= 0 else ("COVER" if delta > 0 else "SELL")
        )
        qty = abs(delta)
        flow = -delta * self.marks[s] - sum(costs.values())
        state["cash"] += flow
        self.positions[s] += delta
        attr = state["attribution"][s]
        attr["cash_flow"] += flow
        attr["cost"] += sum(costs.values())
        attr["turnover"] += qty * self.marks[s]
        basis = state["basis"]
        trade = None
        if old * delta < 0:
            entry = basis[s]
            trade = {
                "symbol": s,
                "entry_date": entry["date"],
                "entry_price": entry["price"],
                "date": day,
                "exit_price": price,
                "quantity": qty,
                "gross_pnl": delta * (entry["price"] - price),
            }
            if not self.positions[s]:
                del basis[s]
        elif old:
            basis[s]["price"] = (abs(old) * basis[s]["price"] + price * qty) / abs(self.positions[s])
        else:
            basis[s] = {"date": day, "price": price}
        return {
            **intent,
            "date": day,
            "symbol": s,
            "price": price,
            "mid": self.marks[s],
            "action": action,
            "quantity": qty,
            "costs": costs,
            "bar_index": state["bar_index"],
            "trade": trade,
        }
