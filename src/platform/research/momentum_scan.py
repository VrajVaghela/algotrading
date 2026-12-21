"""Chan ATS Box 6.1 diagnostics on a fixed, already censored training prefix."""

import math

import numpy as np
import pandas as pd

from .. import limits
from ..strategies.momentum import time_series
from .robustness import add_trial, development, family_hash, lock_dataset, trial_summary

HORIZONS = (1, 5, 10, 25, 60, 120, 250)


def pair_indices(n, lookback, hold, strict):
    stride = lookback + hold if strict else max(lookback, hold)
    return np.arange(lookback, n - hold, stride)


def _cell(prices, lookback, hold, strict):
    t = pair_indices(len(prices), lookback, hold, strict)
    past = prices[t] / prices[t - lookback] - 1
    future = prices[t + hold] / prices[t] - 1
    ok = np.isfinite(past) & np.isfinite(future)
    x, y = past[ok], future[ok]
    n = len(x)
    r = p = None
    if n >= 2 and np.ptp(x) > 1e-14 and np.ptp(y) > 1e-14:
        r = float(np.corrcoef(x, y)[0, 1])
        if n > 3:
            p = (
                0.0
                if abs(r) >= 1
                else math.erfc(abs(math.atanh(r)) * math.sqrt((n - 3) / 2))
            )
    return {"lookback": lookback, "hold": hold, "n": n, "r": r, "p": p}


def scan(close, strict=False):
    if type(strict) is not bool:
        raise ValueError("Expected a boolean strict flag")
    limits.check_work(len(close), len(HORIZONS) ** 2)
    prices = close.where(close > 0).to_numpy(dtype=float)
    cells = [_cell(prices, lags, h, strict) for lags in HORIZONS for h in HORIZONS]
    # Diagnostic nomination, never used to trade the period that supplied the labels.
    selected = max(
        (c for c in cells if c["p"] is not None and c["r"] > 0),
        key=lambda c: c["r"],
        default=None,
    )
    return {
        "horizons": HORIZONS,
        "cells": cells,
        "selected": selected,
        "strict": strict,
        "warnings": [
            "Serial dependence can invalidate approximate two-sided Fisher p-values.",
            "49 comparisons; no multiple-testing adjustment. Highest positive r is exploratory only.",
        ],
    }


def regime(close):
    """Lagged notional exposures, no execution assumptions or parameter selection."""
    ret = close.pct_change(fill_method=None)
    prior = close.shift().rolling(20).mean()
    mr = np.sign(prior - close)
    mom = time_series(close, 250, 25) / 10
    out = pd.DataFrame(index=close.index)
    out["vol_proxy"] = ret.rolling(126).std() * math.sqrt(252)
    for name, signal in (("mr", mr), ("momentum", mom)):
        sample = (ret * signal.shift()).rolling(126)
        sigma = sample.std()
        out[name + "_sr"] = sample.mean() / sigma.where(sigma > 1e-12) * math.sqrt(252)
    return {
        "history": out.rename_axis("date").reset_index().to_dict("records"),
        "warnings": [
            (
                "126-session annualized gross proxies, zero risk-free rate. "
                "Lagged 20-session reversal vs 250/25 momentum; no trading costs or switching signal."
            )
        ],
    }


def report(db, user, panel, spec, default, kind, data):
    name = panel.symbols[0]
    frame = panel.frame(name)
    cutoff = len(frame) * 4 // 5
    # Respect earlier reservations even for a differently cropped feed or selector.
    policies = {family_hash(p): p for p in (default, spec)}
    unreserved = []
    for policy in policies.values():
        allowed, dataset = development(db, user, frame, [policy])
        cutoff = min(cutoff, len(allowed))
        if len(allowed) == len(frame):
            unreserved.append(policy)
    n = cutoff
    if "train_bars" in data:
        n = limits.bounded_int(data["train_bars"], "train_bars", limits.MAX_PANEL_BARS)
    if n > cutoff or n < (3 if kind == "momentum_scan" else 401):
        raise limits.InsufficientData(
            f"Insufficient training sample; {cutoff} development bars available"
        )
    if type(data.get("strict", False)) is not bool:
        raise ValueError("Expected a boolean strict flag")
    if user:
        for policy in unreserved:
            lock_dataset(db, user.id, policy, frame)
    close = panel.close[name].iloc[:n].where(panel.tradable[name].iloc[:n])
    result = (
        scan(close, data.get("strict", False))
        if kind == "momentum_scan"
        else regime(close)
    )
    result.update(
        symbol=name, train_bars=n, through=close.index[-1], excluded=len(frame) - n
    )
    if user and "cells" in result:
        family = family_hash(default)
        for cell in result["cells"]:
            add_trial(
                db,
                user.id,
                family,
                dataset,
                kind,
                "correlation",
                {
                    "params": {**cell, "strict": result["strict"], "train_bars": n},
                    "objective_value": cell["r"],
                },
            )
        db.flush()
        summary = trial_summary(db, user.id, family)
        result["trial_count"] = summary["trial_count"]
        result["warnings"].extend(summary["warnings"])
    return result
