"""Dated month-end decisions, using the configured calendar rather than the next quote."""

from datetime import date, timedelta

from .momentum import ranked_weights

SEASONAL = {
    "january_reversal": "January reversal",
    "monthly_momentum": "Same-month momentum",
    "april_reversal": "April reversal · experimental",
}


class Seasonal:
    def __init__(self, panel, config, rule):
        self.kind = rule["type"]
        self.count = rule.get("params", {}).get("count", 1)
        self.config = config
        self.holidays = set(config.holidays)
        self.prices = panel.close.where(panel.tradable)
        self.rows = {ts.date(): i for i, ts in enumerate(panel.index)}

    def _session(self, day, step):
        while day.weekday() >= 5 or day.isoformat() in self.holidays:
            day += timedelta(days=step)
        return day

    def next_session(self, day):
        return self._session(day + timedelta(days=1), 1)

    def _previous_close(self, year, month):
        return self._session(date(year, month, 1) - timedelta(days=1), -1)

    def _period(self, holding):
        year, month = holding.year, holding.month
        if self.kind == "monthly_momentum":
            start = self._previous_close(year - 1, month)
            end = self._previous_close(year if month == 12 else year - 1, month % 12 + 1)
        elif month == (1 if self.kind == "january_reversal" else 4):
            start = self._previous_close(year - 1, month)
            end = self._previous_close(year, month)
        else:
            return None
        return start, end

    def decision(self, day, valid):
        holding = self.next_session(day)
        if holding.month == day.month and holding.year == day.year:
            return None
        period = self._period(holding)
        if not period:
            return {
                "next_session": holding.isoformat(),
                "reason": "off_season",
                "weights": {},
                "scores": {},
            }

        start, end = period
        members = [s for s in sorted(valid) if self.config.active(s, day.isoformat())]
        scores = {}
        if start in self.rows and end in self.rows:
            first, last = self.prices.iloc[self.rows[start]], self.prices.iloc[self.rows[end]]
            for s in members:
                if first[s] > 0 and last[s] > 0:
                    scores[s] = float(last[s] / first[s] - 1)
        order = scores if self.kind == "monthly_momentum" else {s: -v for s, v in scores.items()}
        weights = ranked_weights(order, self.count, True)
        return {
            "next_session": holding.isoformat(),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "members": members,
            "scores": scores,
            "ranks": sorted(order, key=lambda s: (-order[s], s)),
            "weights": weights,
            "reason": "seasonal_rebalance" if weights else "sparse_history",
        }


def seasonal_report(result, config):
    """Use charged fills and the same end mark as the portfolio tearsheet."""
    kind = config.spec["forecast"]["rules"][0]["type"]
    decisions = []
    for point in result.history:
        signal = point.get("seasonal")
        if signal and "start" in signal:
            decisions.append({"decision_date": point["date"], **signal})
    return {
        "hypothesis": kind,
        "experimental": kind == "april_reversal",
        "decisions": decisions,
        "sparse": sum(d["reason"] == "sparse_history" for d in decisions),
        "cost_inr": sum(sum(f["costs"].values()) for f in result.fills),
        "net_return": result.history[-1]["equity"] / config.initial_capital - 1,
    }
