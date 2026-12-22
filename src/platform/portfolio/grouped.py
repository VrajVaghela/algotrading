"""Whole-basket decisions: an incomplete rebalance never reaches the ledger."""

import math

from ..forecast.engine import basket_target
from ..strategies.mean_reversion import cross_section, xs_weights
from ..strategies.momentum import cross_momentum
from ..strategies.seasonal import SEASONAL, Seasonal


def exact_batch(book, targets, day, leverage):
    reductions, increases, _ = book.batch(targets, day, leverage)
    if any(book.positions[s] + reductions.get(s, 0) + increases.get(s, 0) != q for s, q in targets.items()):
        return None
    return reductions, increases


class AtomicGroup:
    fill_status = None

    def executable(self, book, eligible, date, leverage):
        pending = book.state["pending"]
        self.fill_status = None
        if not pending:
            return {}, {}, 1.0
        # A missing open or membership change cancels the whole stale batch.
        complete = eligible == {s: p["target"] for s, p in pending.items()}
        if complete and any(eligible.values()):
            complete = self.within_tolerance(book, eligible)
        orders = exact_batch(book, eligible, date, leverage) if complete else None
        if orders is not None and not book.approved("execution", date, *orders):
            orders = None
        if orders is None:
            self.fill_status = "batch_rejected"
            pending.clear()
            eligible.clear()
            return {}, {}, 0.0
        self.fill_status = "filled"
        return (*orders, 1.0)


class Basket(AtomicGroup):
    source = "neutral_basket"
    warning = "Neutral basket: common gross budget, simulated borrow; no per-leg volatility target"

    def __init__(self, panel, config, rule):
        params = rule.get("params", {})
        self.gross = params.get("gross", 0.8)
        self.long_only = not config.spec["constraints"].get("allow_short")
        self.schedule = None
        self.seasonal = None
        if rule["type"] in SEASONAL:
            self.source = rule["type"]
            self.seasonal = Seasonal(panel, config, rule)
            self.warning = (
                f"{SEASONAL[self.source]}: weak historical persistence and survivorship risk; "
                "simulated borrow. Check historical membership and exchange holidays."
            )
        elif rule["type"] == "xs_momentum":
            self.source = "xs_momentum"
            self.warning = "25 overlapping tranches; unused and offsetting weights stay in cash"
            self.returns, self.schedule = cross_momentum(panel, config, params, not self.long_only)
        else:
            self.returns = cross_section(panel, config)

    def executable(self, book, eligible, date, leverage):
        pending = book.state["pending"]
        if self.seasonal and pending:
            # Do not open a stale month-end basket after a missing session.
            planned = next(iter(pending.values())).get("next_session")
            if planned and date[:10] != planned:
                eligible.clear()
        orders = super().executable(book, eligible, date, leverage)
        if self.seasonal and self.fill_status == "filled" and any(eligible.values()):
            book.state["holding_month"] = date[:7]
        return orders

    def within_tolerance(self, book, eligible):
        if self.long_only:
            return min(eligible.values()) >= 0
        residual = math.fsum(q * book.marks[s] for s, q in eligible.items())
        tolerance = max(book.marks[s] for s, q in eligible.items() if q)
        return abs(residual) <= tolerance + 1e-9

    def decide(self, replay, i, valid, capital, review):
        book = replay.book
        ts = replay.panel.index[i]
        date = ts.isoformat()
        positions = book.positions
        held = {s for s, q in positions.items() if q}
        signal = None
        if self.seasonal:
            signal = self.seasonal.decision(ts.date(), valid) if review else None
            returns = signal["scores"] if signal else {}
            weights = signal["weights"] if signal else {}
        else:
            returns = self.returns.iloc[i].dropna().to_dict()
            if self.schedule is None:
                weights = xs_weights(returns) if len(returns) >= 2 else {}
            else:
                weights = self.schedule.get(ts, {})
        budget = max(0.0, min(capital * self.gross, book.equity() * replay.risk.max_leverage))
        reason = signal["reason"] if signal else "rebalance"
        residual = None
        targets = positions.copy()
        exits = [replay._exit(s, ts, 0.0) for s in sorted(held & valid)]
        exit_reason = next((r for r in exits if r), None)
        if self.seasonal and held and book.state.get("holding_month") != date[:7]:
            exit_reason = "expired_month"
        if not review or held - valid:
            reason = "ineligible"
        elif exit_reason or book.state["halted"] or budget <= 0:
            targets = dict.fromkeys(positions, 0)
            reason = exit_reason or "forced_flat"
        elif self.seasonal and not signal:
            reason = "between_boundaries"
        elif self.seasonal and not weights:
            targets = dict.fromkeys(positions, 0)
        elif not weights:
            if self.schedule is not None:
                targets = dict.fromkeys(positions, 0)
                reason = "no_active_weights"
            else:
                reason = "insufficient_universe"
        else:
            gross = math.fsum(abs(w) for w in weights.values())
            unit = {s: w / gross for s, w in weights.items()} if gross else weights
            proposed = basket_target(unit, book.marks, budget * gross, long_only=self.long_only)
            residual = proposed["residual"]
            if proposed["accepted"]:
                targets = {s: proposed["targets"].get(s, 0) for s in positions}
                if not any(targets.values()):
                    reason = "tie"
            else:
                reason = "rounding_rejected"
        if targets != positions and exact_batch(book, targets, date, replay.risk.max_leverage) is None:
            reason = "cash_or_leverage"
            targets = positions.copy()
        if signal and weights and targets == positions and reason == "seasonal_rebalance":
            book.state["holding_month"] = signal["next_session"][:7]
        if targets != positions:
            for s, q in targets.items():
                if q or positions[s]:
                    book.state["pending"][s] = {
                        "decision_date": date,
                        "decision_bar": i,
                        "target": q,
                        "reason": reason,
                        "product": replay.execution["product"],
                        **(
                            {"next_session": signal["next_session"]}
                            if signal and any(targets.values())
                            else {}
                        ),
                    }
        details = {
            s: {
                "position": q,
                "target": targets[s],
                "requested": targets[s],
                "delta": targets[s] - q,
                "weight": weights.get(s, 0.0),
                "return": returns.get(s),
                "price": book.marks[s],
                "reason": reason,
                "gross_budget": budget,
                "residual": residual,
                "fill_status": self.fill_status if review else None,
            }
            for s, q in positions.items()
        }
        self.seasonal_signal = {**signal, "outcome": reason} if signal else None
        return details
