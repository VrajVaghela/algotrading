"""Point-in-time forecast calibration. Each fit ends before the current close."""

from dataclasses import dataclass
import math

import numpy as np
import pandas as pd

from .. import limits
from ..sizing import DEFAULT_FORECAST_AVG_ABS
from .rules import RULES


MIN_PRIOR = 250


def _prior(raw):
    values = raw.where(np.isfinite(raw))
    counts = values.count(axis=1).cumsum().shift(1, fill_value=0)
    sums = values.abs().sum(axis=1).cumsum().shift(1, fill_value=0.)
    scalar = DEFAULT_FORECAST_AVG_ABS * counts / sums.where((counts >= MIN_PRIOR) & (sums > 0))
    return scalar, counts


def auto_scalar(raw):
    """Pool symbol-observations, not averages of unequally populated dates."""
    return _prior(raw)[0]


@dataclass
class Calibration:
    raw: pd.DataFrame
    scalar: pd.Series
    capped: pd.DataFrame
    blocked: pd.DataFrame
    prior_count: pd.Series
    fit_start: pd.Series
    fit_end: pd.Series
    method: str
    units: str
    warning: str | None

    def detail(self, symbol, i):
        return dict(raw=self.raw[symbol].iat[i], scalar=self.scalar.iat[i],
                    capped=self.capped[symbol].iat[i], blocked=self.blocked[symbol].iat[i])


def rule_config(rule, vol_span=36):
    if not isinstance(rule, dict) or rule.get("type") not in RULES:
        raise ValueError("Unknown forecast rule type")
    if rule.keys() - {"type", "id", "params", "scalar", "weight"}:
        raise ValueError("Unexpected forecast rule field")
    model = RULES[rule["type"]](limits.bounded_int(vol_span, "vol_span", limits.MAX_PANEL_BARS))
    params = rule.get("params", {})
    if not isinstance(params, dict) or params.keys() - model.fields:
        raise ValueError(f"Unexpected {model.type} parameters")
    scale = rule.get("scalar", model.scalar(params))
    if scale != "auto" and (type(scale) not in (int, float) or not math.isfinite(scale) or scale <= 0):
        raise ValueError("Use a positive scalar or auto when no table scalar applies")
    if model.fixed_scale and scale != 1:
        raise ValueError(f"{model.type} is already scaled; use scalar 1")
    return model, params, scale


def calibrate(panel, rule, *, vol_span=36):
    model, params, scale = rule_config(rule, vol_span)
    raw = model.raw(panel, params).replace([np.inf, -np.inf], np.nan).where(panel.tradable)
    prior, counts = _prior(raw)
    dates = panel.index.to_series()
    used = dates.where(raw.notna().any(axis=1))
    if scale == "auto":
        method, scale_series = "auto", prior
        fit_end = used.ffill().shift()
        fit_start = used.where(used.notna().cumsum().eq(1)).ffill().shift()
    else:
        method = "table_49" if model.type == "ewmac" and "scalar" not in rule else "fixed"
        scale_series = pd.Series(float(scale), index=panel.index)
        fit_start = fit_end = pd.Series(pd.NaT, index=panel.index, dtype=dates.dtype)
    capped = raw.mul(scale_series, axis=0).clip(-20., 20.)
    blocked = pd.DataFrame(None, index=panel.index, columns=panel.symbols, dtype=object)
    blocked.loc[scale_series.isna(), :] = "Need 250 prior observations and nonzero mean absolute forecast"
    blocked[raw.isna()] = "Rule warm-up, missing inputs or zero volatility/range"
    blocked[~panel.tradable] = "Missing or ineligible candle"
    return Calibration(raw, scale_series, capped, blocked, counts, fit_start, fit_end,
                       method, model.units, model.warning)


def scalar_estimate(panel, rules, vol_span=36):
    if not isinstance(rules, list) or not rules:
        raise ValueError("Supply a nonempty rules array")
    limits.check_work(len(panel.index), len(panel.symbols), len(rules))
    warnings = list(dict.fromkeys(w for m in panel.meta.values() for w in m.get("warnings", [])))
    rows, names = [], set()
    for num, rule in enumerate(rules):
        limits.remaining()
        batch = calibrate(panel, rule, vol_span=vol_span)
        key = rule.get("id", f"{rule['type']}_{num+1}")
        if not isinstance(key, str) or not key.strip() or key in names:
            raise ValueError("Expected unique rule identifiers")
        names.add(key)
        if batch.warning:
            warnings.append(batch.warning)
        rows.append(dict(id=key, type=rule["type"], method=batch.method, units=batch.units,
                         scalar=batch.scalar.iat[-1], prior_count=batch.prior_count.iat[-1],
                         fit_start=batch.fit_start.iat[-1], fit_end=batch.fit_end.iat[-1],
                         symbols={s: batch.detail(s, -1) for s in panel.symbols}))
    return dict(as_of=panel.index[-1], rules=rows, warnings=list(dict.fromkeys(warnings)),
                forecast_units="forecast points capped to [-20,20]", market_data=panel.meta)
