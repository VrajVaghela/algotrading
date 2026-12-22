"""Close observations against prior statistics; no same-bar execution."""

import math

import numpy as np
import pandas as pd

from .. import limits


def settings(params, band=False):
    lookback = params.get("lookback", 20)
    hold = params.get("max_hold")
    fit = params.get("fit_window", 60)
    if lookback != "half_life" and (type(lookback) is not int or not 2 <= lookback <= 5000):
        raise ValueError("Use an integer lookback of 2–5000 bars or half_life")
    if hold not in (None, "half_life") and (type(hold) is not int or not 1 <= hold <= 5000):
        raise ValueError("Use a positive max_hold up to 5000 bars or half_life")
    if type(fit) is not int or not 5 <= fit <= 5000:
        raise ValueError("Use 5–5000 prior bars for fit_window")
    if band:
        entry = params.get("entry_z", 1)
        if type(entry) not in (float, int) or not math.isfinite(entry) or entry <= 0:
            raise ValueError("Use a positive entry_z")
        if type(params.get("scale_in", False)) is not bool:
            raise ValueError("scale_in must be boolean")
    return lookback, hold, fit


def _prior_life(close, window):
    # Δp on lagged p with an intercept over the previous `window` prices.
    lagged = close.shift(2).rolling(window - 1)
    variance = lagged.var()
    slope = lagged.cov(close.diff().shift()) / variance.where(variance > 0)
    life = -math.log(2) / slope.where(slope < 0)
    return life.round().clip(5, 250)


def band_signals(z, entry, scale_in, holds):
    """Crossing or expiry consumes the row, even when it overshoots the far band."""
    side = 0
    expiry = None
    out = []
    for i, value in enumerate(z):
        if side and ((expiry is not None and i >= expiry) or value * side >= 0):
            side = 0
            out.append(0.0)
            continue
        if not math.isfinite(value):
            out.append(np.nan)
            continue
        if not side and abs(value) > entry:
            hold = holds[i]
            if hold is not None and not math.isfinite(hold):
                out.append(np.nan)
                continue
            side = 1 if value < 0 else -1
            expiry = i + hold if hold else None
        out.append(max(-20.0, min(20.0, -10 * value / entry)) if scale_in and side else 10.0 * side)
    return out


def reversion(close, params, *, band=False):
    lookback, hold, fit = settings(params, band)
    life = _prior_life(close, fit) if "half_life" in (lookback, hold) else None
    if lookback == "half_life":
        values = close.to_numpy(dtype=float)
        z = np.full(len(close), np.nan)
        for i, n in enumerate(life):
            if not np.isfinite(n) or i < n:
                continue
            window = values[i - int(n) : i]
            sigma = window.std(ddof=1)
            if sigma > 0:
                z[i] = (values[i] - window.mean()) / sigma
    else:
        prior = close.shift().rolling(lookback)
        sigma = prior.std()
        z = ((close - prior.mean()) / sigma.where(sigma > 0)).to_numpy()
    holds = life.to_numpy() if hold == "half_life" else [hold] * len(close)
    if band:
        signals = band_signals(z, params.get("entry_z", 1), params.get("scale_in", False), holds)
    else:
        signals = -z
        if hold is not None:
            side = 0
            expiry = 0
            for i, value in enumerate(signals):
                if side and i >= expiry:
                    signals[i] = 0.0
                    side = 0
                elif math.isfinite(value):
                    if not value:
                        side = 0
                    elif value * side <= 0:
                        if not math.isfinite(holds[i]):
                            signals[i] = np.nan
                            continue
                        expiry = i + holds[i]
                        side = np.sign(value)
    return pd.Series(signals, index=close.index)


def xs_weights(returns):
    """Zero-net and unit-gross dollar weights before rounding."""
    if not returns or not all(math.isfinite(r) for r in returns.values()):
        raise ValueError("Expected eligible, finite cross-sectional returns")
    average = math.fsum(returns.values()) / len(returns)
    scores = {s: average - r for s, r in returns.items()}
    gross = math.fsum(abs(v) for v in scores.values())
    return {s: v / gross if gross > 1e-12 else 0.0 for s, v in scores.items()}


def cross_section(panel, config):
    """Membership and quality must be known at both endpoints of each return."""
    active = pd.DataFrame(
        {s: [config.active(s, d.date().isoformat()) for d in panel.index] for s in panel.symbols},
        index=panel.index,
    )
    limits.check_work(len(panel.index), len(panel.symbols))
    return panel.close.where(panel.tradable & active).pct_change(fill_method=None)


def gap_ranks(candidates):
    """Negative gaps only; break equal scores deterministically by symbol."""
    return sorted((s for s, v in candidates.items() if v < 0), key=lambda s: (candidates[s], s))[:10]


def buy_on_gap(opening, prior_low, sigma, average):
    gap = (opening - prior_low) / prior_low
    return gap if gap < -sigma and opening > average else None
