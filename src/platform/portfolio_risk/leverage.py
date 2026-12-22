"""Historical and empirical growth on common paths with initial wealth included in the peak."""

import numpy as np

from .. import limits
from .kelly import finite_array, nonnegative


def _stats(path, leverage):
    scaled = path * leverage
    if np.any(scaled <= -1):
        return None, 1.0
    changes = np.log1p(scaled)
    wealth = changes.cumsum(axis=-1)
    peaks = np.maximum(0.0, np.maximum.accumulate(wealth, axis=-1))
    worst = (-np.expm1(wealth - peaks)).max(axis=-1)
    return float(changes.mean()), float(np.quantile(worst, 0.95, method="higher"))


def growth(returns, *, cap=2.0, budget=0.2, points=21, draws=100, horizon=126, seed=0):
    cap = nonnegative(cap, "gross cap")
    budget = nonnegative(budget, "drawdown budget")
    if budget >= 1 or type(seed) is not int or seed < 0:
        raise ValueError("Expected drawdown fraction below one and nonnegative integer seed")
    n = limits.bounded_int(points, "grid points", limits.MAX_GRID)
    paths = limits.bounded_int(draws, "paths", limits.MAX_MC)
    length = limits.bounded_int(horizon, "horizon", limits.MAX_PANEL_BARS)
    r = finite_array(returns, "returns")
    if n < 2 or r.ndim != 1 or r.size < 2:
        raise ValueError("Expected at least two grid points and two portfolio returns")
    limits.bounded_int(r.size, "training returns", limits.MAX_PANEL_BARS)
    limits.check_work(n, r.size + paths * length)
    worst = float(r.min())
    bound = budget / -worst if worst < 0 else None
    simulated = np.random.default_rng(seed).choice(r, size=(paths, length))
    grid = np.linspace(0.0, cap, n)
    # Evaluate the exact single-period ceiling when it falls between grid points.
    if bound is not None and 0 < bound < cap and n > 2:
        grid[1 + np.argmin(abs(grid[1:-1] - bound))] = bound
    curve = []
    for factor in np.unique(grid):
        limits.remaining()
        historical, dd = _stats(r, factor)
        empirical, p95 = _stats(simulated, factor)
        violations = []
        if historical is None or empirical is None:
            violations.append("ruin")
        if bound is not None and factor > bound + 1e-12:
            violations.append("one_period")
        if dd > budget + 1e-12:
            violations.append("historical_drawdown")
        if p95 > budget + 1e-12:
            violations.append("simulated_drawdown")
        curve.append(
            {
                "factor": float(factor),
                "historical": historical,
                "empirical": empirical,
                "max_drawdown": dd,
                "p95_drawdown": p95,
                "violations": violations,
            }
        )
    feasible = [row for row in curve if not row["violations"]]
    best = {key: max(feasible, key=lambda row: row[key])["factor"] for key in ("historical", "empirical")}
    ceiling = feasible[-1]["factor"]
    binding = ["gross_cap"] if ceiling == cap else curve[len(feasible)]["violations"]
    warnings = ["IID empirical sampling ignores serial dependence and unobserved tail risks."]
    if bound is None:
        warnings.append("No observed loss: one-period bound undefined, not evidence of safety.")
    return {
        "curve": curve,
        "best": best,
        "one_period_bound": bound,
        "worst_return": worst,
        "feasible_ceiling": ceiling,
        "binding": binding,
        "warnings": warnings,
        "seed": seed,
        "draws": paths,
        "horizon": length,
        "budget": budget,
    }
