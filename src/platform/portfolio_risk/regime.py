"""As-published India VIX observations for daily simulation, never revised backwards."""

from bisect import bisect_right
from datetime import date

import pandas as pd

from .. import limits
from ..marketdata.base import IST
from .kelly import nonnegative


class IndiaVix:
    def __init__(self, threshold, observations, action="flat", max_age_days=3):
        self.threshold = nonnegative(threshold, "VIX threshold")
        if not self.threshold or action not in ("flat", "half") or not isinstance(observations, list):
            raise ValueError("Supply positive VIX threshold, flat/half action and dated observations")
        self.action = action
        self.age = limits.bounded_int(max_age_days, "max_age_days", 31)
        if len(observations) > limits.MAX_PANEL_BARS:
            raise limits.LimitExceeded("Reduce VIX observations")
        self.times, self.rows = [], []
        latest = None
        for row in observations:
            if not isinstance(row, dict) or row.keys() != {"date", "published_at", "value"}:
                raise ValueError("Supply VIX date, published_at and value")
            observed = date.fromisoformat(row["date"])
            stamp = pd.Timestamp(row["published_at"])
            value = nonnegative(row["value"], "VIX")
            if (
                not value
                or stamp.tzinfo is None
                or stamp.tz_convert(IST).date() < observed
                or self.times
                and stamp <= self.times[-1]
            ):
                raise ValueError(
                    "Require positive VIX and increasing zoned publication times after observation"
                )
            self.times.append(stamp)
            if latest is None or observed >= latest[0]:
                latest = (observed, row)
            self.rows.append(latest)

    def as_of(self, session, opening=False):
        day = pd.Timestamp(session)
        day = day.tz_localize(IST) if day.tzinfo is None else day.tz_convert(IST)
        clock = day.normalize() + pd.Timedelta(minutes=555 if opening else 930)
        i = bisect_right(self.times, clock) - 1
        if i < 0:
            return {"status": "missing", "observation": None}
        observed, row = self.rows[i]
        stale = (clock.date() - observed).days > self.age
        return {
            "status": "stale" if stale else self.action if row["value"] >= self.threshold else "normal",
            "observation": row,
        }
