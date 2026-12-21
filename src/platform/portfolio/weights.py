"""Prior-only instrument fits (Carver ch. 11 and App. C). No executable orders."""

from copy import deepcopy

import numpy as np
import pandas as pd

from .. import limits
from ..forecast.combine import MIN_PAIRS
from ..forecast.handcraft import handcraft
from ..research.walkforward import evaluate
from .idm import correlation_inputs, idm

DRAWS = 100
MIN_BOOTSTRAP = 100
TOL = 1e-7


def check_portfolio_work(panel, method, n_rules):
    """Bound simulated bar-symbol work before running any independent books."""
    work = len(panel.index) * n_rules**2
    if method == "bootstrap" and len(panel.index) > MIN_BOOTSTRAP:
        years = panel.index.year
        starts = np.flatnonzero(years[1:] != years[:-1]) + 1
        # At most one initial readiness draw, then a draw at each annual boundary.
        work += DRAWS * (MIN_BOOTSTRAP // 10 + sum(int(i) // 10 for i in starts if i > MIN_BOOTSTRAP))
    limits.check_work(work, len(panel.symbols))


def _solve(mu, covariance, max_iterations):
    """Batched projected gradient. Residual is the projected KKT map / ||mu||∞."""
    if (
        mu.ndim != 2
        or not mu.shape[1]
        or covariance.shape != (*mu.shape, mu.shape[1])
        or not np.isfinite(mu).all()
        or not np.isfinite(covariance).all()
        or not np.allclose(covariance, covariance.swapaxes(1, 2))
    ):
        raise ValueError("Expected finite means and symmetric covariance matrices")
    eigen = np.linalg.eigvalsh(covariance)
    if np.any(eigen[:, 0] < -1e-10):
        raise ValueError("Expected positive semidefinite covariance")
    # One percent of the largest eigenvalue bounds the condition number by 101.
    ridge = np.maximum(1e-12, eigen[:, -1] * 0.01)
    c = covariance + np.eye(mu.shape[1]) * ridge[:, None, None]
    scale = (eigen[:, -1] + ridge)[:, None]
    norm = np.maximum(np.max(np.abs(mu), axis=1), np.finfo(float).tiny)
    fallback = (mu <= 0).all(axis=1)
    x = np.zeros_like(mu)
    for iteration in range(1, max_iterations + 1):
        if iteration % 100 == 0:
            limits.remaining()
        gradient = np.einsum("bij,bj->bi", c, x) - mu
        nxt = np.maximum(x - gradient / scale, 0.0)
        residual = np.max(np.abs((nxt - x) * scale), axis=1) / norm
        if np.all((residual <= TOL) & (fallback | (x.sum(axis=1) > 0))):
            x[fallback] = 1.0
            return x / x.sum(axis=1, keepdims=True), residual, ridge, fallback, iteration
        x = nxt
    raise ValueError("Portfolio fit did not converge; no partial weights returned")


def tangency(mu, covariance, *, max_iterations=3000):
    weights, residual, ridge, fallback, steps = _solve(
        np.asarray(mu, dtype=float)[None, :], np.asarray(covariance, dtype=float)[None, :], max_iterations
    )
    return {
        "weights": weights[0].tolist(),
        "residual": float(residual[0]),
        "ridge": float(ridge[0]),
        "fallback": bool(fallback[0]),
        "iterations": steps,
    }


def bootstrap_weights(net, *, seed=0):
    """Sample synchronized contiguous blocks of aligned observations, never individual columns."""
    if type(seed) is not int or seed < 0:
        raise ValueError("Use a nonnegative integer seed")
    net = net.sort_index(axis=1).dropna()
    if len(net) < MIN_BOOTSTRAP:
        raise limits.InsufficientData("Bootstrap requires 100 prior complete net returns")
    length = len(net) // 10
    limits.check_work(length, len(net.columns), DRAWS)
    sigma = net.std(ddof=1)
    if (sigma <= 0).any() or not np.isfinite(sigma).all():
        raise ValueError("Cannot volatility-normalize constant subsystem returns")
    normalized = (net / sigma).to_numpy()
    starts = np.random.default_rng(seed).integers(0, len(net) - length + 1, size=DRAWS)
    samples = normalized[starts[:, None] + np.arange(length)]
    mu = samples.mean(axis=1)
    centered = samples - mu[:, None, :]
    covariance = centered.swapaxes(1, 2) @ centered / (length - 1)
    weights, residual, ridge, fallback, iterations = _solve(mu, covariance, 3000)
    overall_negative = bool((normalized.mean(axis=0) <= 0).all())
    average = weights.mean(axis=0)
    if overall_negative:
        average[:] = 1 / len(average)
    return {
        "weights": dict(zip(net.columns, average.tolist())),
        "seed": seed,
        "starts": starts.tolist(),
        "length": length,
        "equal_draws": int(fallback.sum()),
        "all_nonpositive": overall_negative,
        "max_residual": float(residual.max()),
        "iterations": iterations,
        "ridge": ridge.tolist(),
        "daily_vol": sigma.to_dict(),
        "means": dict(zip(net.columns, normalized.mean(axis=0).tolist())),
    }


def subsystem_returns(panel, spec, *, initial_capital=100000.0, commission=0.001, slippage=0.0005):
    """Run each system at weight one and IDM one on its own calendar."""
    if not isinstance(spec, dict) or "forecast" not in spec:
        raise ValueError("A forecast strategy is required for subsystem returns")
    n = len(spec["forecast"]["rules"])
    limits.check_work(len(panel.index), len(panel.symbols), n**2)
    net = {}
    for name in sorted(panel.symbols):
        limits.remaining()
        system = deepcopy(spec)
        system.setdefault("universe", {})["symbols"] = [name]
        frame = panel.frame(name)
        result = evaluate(
            frame,
            system,
            initial_capital=initial_capital,
            commission=commission,
            slippage=slippage,
            request_timeframe="1d",
            liquidate=False,
        )
        curve = result.equity_curve.set_index("date")
        if (curve.equity <= 0).any():
            raise ValueError(f"Subsystem {name} exhausted its capital")
        # Do not treat a warm-up, missing candle or multi-session gap as a daily return.
        active = curve.detail.map(lambda d: d["reason"] not in ("blocked", "ineligible")).cummax()
        marks = curve.equity.where(active).reindex(panel.index).where(panel.tradable[name])
        net[name] = marks.pct_change(fill_method=None)
    return pd.DataFrame(net, index=panel.index)


def fit_schedule(net, price_returns, *, method="equal", seed=0, static=False, industries=None):
    """Each date refers to the last frozen fit. Refit at readiness and the first bar each year."""
    if method not in ("equal", "handcrafted", "bootstrap"):
        raise ValueError("Use equal, handcrafted or bootstrap weights")
    if type(seed) is not int or seed < 0 or type(static) is not bool:
        raise ValueError("Use a nonnegative integer seed and a boolean static flag")
    if (
        not net.index.equals(price_returns.index)
        or not net.index.is_monotonic_increasing
        or not net.index.is_unique
        or not net.columns.is_unique
        or not len(net.columns)
        or set(net.columns) != set(price_returns.columns)
    ):
        raise ValueError("Use aligned net and price returns")
    if industries is not None and (
        not isinstance(industries, dict)
        or industries.keys() - set(net.columns)
        or any(not isinstance(v, str) for v in industries.values())
    ):
        raise ValueError("Expected industry labels keyed by symbol")
    names = sorted(net.columns)
    net, prices = net[names], price_returns[names]
    prior_n = net.notna().all(axis=1).cumsum().shift(1, fill_value=0)
    prior_p = prices.notna().all(axis=1).cumsum().shift(1, fill_value=0)
    readiness = list(
        zip(
            net.index.year,
            prior_n >= MIN_PAIRS,
            prior_p >= MIN_PAIRS,
            (prior_n >= MIN_BOOTSTRAP) & (method == "bootstrap"),
        )
    )
    refits = [i for i, key in enumerate(readiness) if i == 0 or key != readiness[i - 1]]
    work = len(net)
    if method == "bootstrap":
        work += sum(DRAWS * (int(prior_n.iat[i]) // 10) for i in refits if prior_n.iat[i] >= MIN_BOOTSTRAP)
    limits.check_work(work, len(names))
    history = []
    for i, end in zip(refits, refits[1:] + [len(net)]):
        limits.remaining()
        prior = net.iloc[:i].dropna()
        price = prices.iloc[:i].dropna()
        h, source = correlation_inputs(prior, price, static=static, industries=industries)
        weights = dict.fromkeys(names, 1 / len(names))
        warnings = []
        if source == "table_54":
            warnings.append("Table 54 proxy: same country, .70 different/unknown industry, .80 same industry")
        elif source == "price_proxy":
            warnings.append("Price-return proxy × " + ("1 (static)" if static else "0.7 (dynamic)"))
        bootstrap = craft = None
        if method == "handcrafted":
            craft = handcraft(h)
            weights = dict(zip(names, craft["weights"]))
            warnings.extend(craft["warnings"])
        elif method == "bootstrap":
            if len(prior) >= MIN_BOOTSTRAP and source == "subsystem":
                bootstrap = bootstrap_weights(prior, seed=seed)
                weights = bootstrap["weights"]
                if bootstrap["all_nonpositive"]:
                    warnings.append("All average returns nonpositive; equal weights")
                elif bootstrap["equal_draws"]:
                    warnings.append("Nonpositive opportunities used equal weights in some draws")
            else:
                warnings.append("Equal weights until 100 prior, varying subsystem returns are available")
        used = prior if source == "subsystem" else price.iloc[:0] if source == "table_54" else price
        fit = {
            "as_of": net.index[i],
            "method": method,
            "weights": weights,
            "source": source,
            "symbols": names,
            "fit_start": used.index[0] if len(used) else None,
            "fit_end": used.index[-1] if len(used) else None,
            "observations": len(used),
            "correlations": h.tolist(),
            "idm": idm(list(weights.values()), h),
            "price_observations": len(price),
            "net_observations": len(prior),
            "bootstrap": bootstrap,
            "handcraft": craft,
            "warnings": warnings,
        }
        history.extend([fit] * (end - i))
    return history
