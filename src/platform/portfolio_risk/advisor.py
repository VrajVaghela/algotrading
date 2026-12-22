"""Carver tables 25 and 26. All targets are annual fractions; never apply implicitly."""

import math

import numpy as np

from .kelly import nonnegative
from .stops import TURNOVER

TABLES = {
    "systematic": ((0.25, 0.40, 0.50, 0.75, 1.0), (12, 20, 25, 37, 50), (6, 10, 12, 19, 25)),
    "allocator": ((0.20, 0.30, 0.40, 0.50), (10, 15, 20, 20), None),
    "semi_auto": ((0.20, 0.30, 0.40, 0.50), (10, 15, 20, 25), (5, 7, 10, 12)),
}


def advice(expected_sr, profile="systematic", negative_skew=False, personal_cap=1.0):
    if type(expected_sr) not in (int, float) or not math.isfinite(expected_sr):
        raise ValueError("Expected finite annual net Sharpe")
    if profile not in TABLES or type(negative_skew) is not bool:
        raise ValueError("Use systematic, allocator or semi_auto and a boolean skew flag")
    cap = nonnegative(personal_cap, "personal cap")
    if cap > 1:
        raise ValueError("Use annual cap as a fraction up to 1")
    sr, regular, negative = TABLES[profile]
    if negative_skew and negative is None:
        raise ValueError("Table 26 has no negative-skew allocator column")
    column = negative if negative_skew else regular
    target = float(np.interp(expected_sr, [0, *sr], [0, *column])) / 100
    table = 25 if profile == "systematic" else 26
    notes = [f"Table {table}, {profile}, {'negative' if negative_skew else 'ordinary'} skew."]
    if expected_sr <= 0:
        notes.append("No positive net Sharpe: do not allocate risk.")
    elif expected_sr > sr[-1]:
        notes.append(f"Capped at the highest printed Sharpe ({sr[-1]}).")
    elif expected_sr not in sr:
        notes.append("Linear interpolation between adjacent rows, including the origin.")
    if target > cap:
        notes.append(f"Personal cap lowers {target:.2%} to {cap:.2%}.")
    return {
        "profile": profile,
        "expected_sr": expected_sr,
        "table_target": target,
        "target": min(cap, target),
        "adjustments": notes,
        "turnover": TURNOVER,
    }
