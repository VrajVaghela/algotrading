"""Completed-bar trailing levels in price points. Do not assume intrabar ordering."""

import math

# Carver Table 38: approximate round trips per year including sizing adjustments.
TURNOVER = {1: 64, 2: 29, 3: 15, 4: 8, 8: 4, 10: 2}


def trail(previous, direction, high, low, close, sigma, x=4.0):
    if direction not in (-1, 1) or not 0 < low <= close <= high or not math.isfinite(high):
        raise ValueError("Invalid trailing stop observation")
    extreme = high if direction == 1 else low
    if previous:
        if previous["direction"] != direction:
            raise ValueError("Inconsistent stop checkpoint")
        extreme = direction * max(direction * extreme, direction * previous["extreme"])
        prior = previous["sigma"]
        if not math.isfinite(sigma) or sigma <= 0 or abs(sigma - prior) <= 0.25 * prior:
            sigma = prior
    if not math.isfinite(sigma) or sigma <= 0:
        raise ValueError("Need positive daily volatility at entry")
    level = extreme - direction * x * sigma
    if previous:
        level = direction * max(direction * previous["level"], direction * level)
    return {
        "direction": direction,
        "extreme": extreme,
        "sigma": sigma,
        "level": level,
        "hit": bool(direction * (close - level) <= 0),
    }
