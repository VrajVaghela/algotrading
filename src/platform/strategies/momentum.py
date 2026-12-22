"""Momentum signals at their observation event, never fill prices."""

from collections import deque

import numpy as np
import pandas as pd

from .. import limits


def time_series(close, lookback, hold):
    return 10 * np.sign(close.diff(lookback)).rolling(hold).mean()


def ranked_weights(scores, count, short):
    """One ordered list: alphabetical ties, disjoint sides even on a complete tie."""
    names = sorted(scores, key=lambda s: (-scores[s], s))
    if len(names) < count * (2 if short else 1):
        return {}
    unit = (0.5 if short else 1) / count
    weights = dict.fromkeys(names[:count], unit)
    if short:
        weights.update(dict.fromkeys(names[-count:], -unit))
    return weights


def tranches(scores, eligible, count, short):
    """Age on the session clock. A missing cohort leaves its 1/25 budget idle."""
    live = deque(maxlen=25)
    rows = []
    for row, valid in zip(scores.to_dict("records"), eligible.to_dict("records")):
        limits.remaining()
        pool = {s: v for s, v in row.items() if valid[s] and np.isfinite(v)}
        live.append(ranked_weights(pool, count, short))
        weights = dict.fromkeys(row, 0.0)
        for j, cohort in enumerate(live):
            if not all(valid[s] for s in cohort):
                live[j] = {}
                continue
            for s, w in cohort.items():
                weights[s] += w / 25
        rows.append({s: w for s, w in weights.items() if abs(w) > 1e-12})
    return rows


def cross_momentum(panel, config, params, short):
    sessions = [d for d in panel.index if config.review(d.date())]
    active = pd.DataFrame(
        {
            s: [config.active(s, d.date().isoformat()) for d in sessions]
            for s in panel.symbols
        },
        index=sessions,
    )
    eligible = panel.tradable.loc[sessions] & active
    close = panel.close.loc[sessions].where(eligible)
    scores = close.shift(params.get("skip", 0)) / close.shift(252) - 1
    scores = scores.where(eligible)
    rows = tranches(scores, eligible, params.get("count", 1), short)
    return scores.reindex(panel.index), dict(zip(sessions, rows))


def opening_momentum(opening, prior_high, prior_low, sigma, allow_short):
    if opening > prior_high * (1 + 0.1 * sigma):
        return 1
    if allow_short and opening < prior_low * (1 - 0.1 * sigma):
        return -1
    return 0
