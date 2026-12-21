"""Single-instrument directional transforms, evaluated on completed daily closes."""

from abc import ABC, abstractmethod
import math
from typing import ClassVar

import numpy as np
import pandas as pd

from .. import limits
from ..data.panel import Panel
from ..dsl import validate_spec
from ..dsl_strategy import _compute_indicators, predicate_values
from ..marketdata.base import ist
from ..sizing import DAILY_VOL_DIVISOR
from ..strategies.mean_reversion import reversion, settings
from ..strategies.momentum import time_series
from .vol import ewma_vol


TABLE_49 = {2: 10.6, 4: 7.5, 8: 5.3, 16: 3.75, 32: 2.65, 64: 1.87}


class ForecastRule(ABC):
    type: ClassVar[str]
    multi_instrument = False
    default_scalar = None
    fixed_scale = False
    fields = frozenset()
    units = "forecast points"
    warning = None

    def __init__(self, vol_span=36):
        self.vol_span = vol_span

    def scalar(self, params):
        return self.default_scalar

    @abstractmethod
    def raw(self, panel: Panel, params: dict) -> pd.DataFrame:
        """A matrix of raw values; missing or blocked observations remain NaN."""


RULES: dict[str, type[ForecastRule]] = {}


def register(cls):
    RULES[cls.type] = cls
    return cls


@register
class EWMAC(ForecastRule):
    type = "ewmac"
    fields = {"fast", "slow"}
    units = "daily price volatility multiples"

    def periods(self, params):
        fast = limits.bounded_int(params.get("fast", 16), "fast", limits.MAX_PANEL_BARS)
        slow = limits.bounded_int(params.get("slow", 4*fast), "slow", limits.MAX_PANEL_BARS)
        if slow <= fast:
            raise ValueError("EWMAC slow must exceed fast")
        return fast, slow

    def scalar(self, params):
        fast, slow = self.periods(params)
        return TABLE_49.get(fast) if slow == 4*fast else None

    def raw(self, panel, params):
        fast, slow = self.periods(params)
        price = panel.close.where(panel.tradable)

        def ema(n):
            return price.ewm(span=n, min_periods=n, adjust=False, ignore_na=True).mean()

        return (ema(fast) - ema(slow)) / (price * ewma_vol(price, self.vol_span))


@register
class Breakout(ForecastRule):
    type = "breakout"
    fields = {"lookback"}
    default_scalar = "auto"
    units = "fraction of trailing close range"

    def period(self, params):
        length = limits.bounded_int(params.get("lookback", 40), "lookback", limits.MAX_PANEL_BARS)
        if length < 2:
            raise ValueError("Breakout requires a lookback of at least two")
        return length

    def raw(self, panel, params):
        length = self.period(params)
        price = panel.close.where(panel.tradable)
        high, low = price.rolling(length).max(), price.rolling(length).min()
        deviation = (price - (high+low)/2) / (high-low).where(high > low)
        smooth = deviation.ewm(span=max(1, round(length/4)), adjust=False, ignore_na=True).mean()
        return smooth.where(deviation.notna())


@register
class LinearReversion(ForecastRule):
    type = "zscore_mr"
    fields = {"lookback", "max_hold", "fit_window"}
    units = "negative prior-window z"
    band = False

    def scalar(self, params):
        settings(params, self.band)
        return 1. if self.band else 10.

    def raw(self, panel, params):
        return panel.close.where(panel.tradable).apply(
            lambda close: reversion(close, params, band=self.band)
        )


@register
class BandReversion(LinearReversion):
    type = "bollinger_mr"
    fields = LinearReversion.fields | {"entry_z", "scale_in"}
    units = "forecast points"
    band = True
    fixed_scale = True


@register
class TimeMomentum(ForecastRule):
    type = "ts_momentum"
    fields = {"lookback", "hold"}
    fixed_scale = True

    def scalar(self, params):
        for key, default in (("lookback", 250), ("hold", 25)):
            limits.bounded_int(params.get(key, default), key, limits.MAX_PANEL_BARS)
        return 1.

    def raw(self, panel, params):
        return time_series(panel.close.where(panel.tradable), int(params.get("lookback", 250)),
                           int(params.get("hold", 25)))


@register
class NoRuleLong(ForecastRule):
    type = "no_rule_long"
    default_scalar = 1.
    fixed_scale = True

    def raw(self, panel, params):
        return pd.DataFrame(10., index=panel.index, columns=panel.symbols).where(panel.tradable)


@register
class DSLCondition(ForecastRule):
    type = "dsl_condition"
    fields = {"long", "short", "indicators"}
    default_scalar = 1.
    fixed_scale = True

    def condition(self, params):
        entry = {k: params[k] for k in ("long", "short") if k in params}
        if any("stop_pct" in s or "take_pct" in s for s in entry.values()):
            raise ValueError("Forecast predicates cannot reference a position")
        return validate_spec(dict(entry=entry, indicators=params.get("indicators", [])))

    def raw(self, panel, params):
        spec = self.condition(params)
        ids = [ind["id"] for ind in spec["indicators"]]
        values = pd.DataFrame(np.nan, index=panel.index, columns=panel.symbols)
        for sym in panel.symbols:
            if "error" in panel.meta[sym]:
                continue
            df = _compute_indicators(panel.frame(sym), spec)
            for row in df.to_dict("records"):
                if not row["tradable"] or any(not np.isfinite(row[k]) for k in ids):
                    continue
                conditions = predicate_values(spec, row, None)
                values.at[row["date"], sym] = 10. * (int(conditions["BUY"]) - int(conditions["SHORT"]))
        return values


def carry(dividend_yield, funding, sigma):
    return np.clip(30 * (dividend_yield - funding) / (DAILY_VOL_DIVISOR * sigma), -20., 20.)


def _rate(value, index):
    def number(v):
        if type(v) not in (float, int) or not math.isfinite(v) or not 0 <= v <= 1:
            raise ValueError("Carry requires explicit annual dividend and funding fractions in [0,1]")
        return float(v)

    if not isinstance(value, list):
        return pd.Series(number(value), index=index)
    limits.bounded_int(len(value), "dated rate observations", limits.MAX_PANEL_BARS)
    times = pd.DatetimeIndex([ist(r["date"]) for r in value])
    if times.has_duplicates or not times.is_monotonic_increasing:
        raise ValueError("Dated rates must be unique and increasing by availability date")
    return pd.Series([number(r["value"]) for r in value], index=times).reindex(index, method="ffill")


@register
class EquityCarry(ForecastRule):
    type = "carry_equity"
    fields = {"dividend_yield", "funding"}
    default_scalar = 1.
    fixed_scale = True
    warning = ("Carry uses stated annual assumptions or their availability dates; no demeaning. "
               "Negative standalone carry implies flat in a long-only account.")

    def raw(self, panel, params):
        vol = ewma_vol(panel.close.where(panel.tradable), self.vol_span)
        weeks = panel.index.tz_localize(None).to_period("W-FRI")
        out = pd.DataFrame(index=panel.index, columns=panel.symbols, dtype=float)
        for sym in panel.symbols:
            def rate(name):
                value = params.get(name)
                return _rate(value.get(sym) if isinstance(value, dict) else value, panel.index)

            updates = carry(rate("dividend_yield"), rate("funding"), vol[sym])
            # First eligible review each week, without copying it into earlier rows.
            valid = updates.notna()
            first = valid & (valid.groupby(weeks).cumsum() == 1)
            out[sym] = updates.where(first).groupby(weeks).ffill().where(valid)
        return out
