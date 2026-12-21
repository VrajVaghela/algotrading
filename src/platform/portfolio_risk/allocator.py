"""Training-only risk scenarios. Inputs are synchronous, already net of costs and funding."""

import numpy as np

from .. import limits
from ..forecast.handcraft import handcraft
from .kelly import describe, finite_array, solve
from .leverage import growth


def training(data):
    rows = data.get("returns")
    if not isinstance(rows, list):
        raise TypeError("Expected chronological net excess returns")
    limits.bounded_int(len(rows), "observations", limits.MAX_PANEL_BARS)
    n = limits.bounded_int(data.get("train_bars", len(rows) * 4 // 5), "train_bars", limits.MAX_PANEL_BARS)
    if n < 2 or n > len(rows):
        raise limits.InsufficientData("Supply at least two training observations within the sample")
    sample = finite_array(rows[:n], "training returns")
    if sample.ndim == 1:
        sample = sample[:, None]
    if sample.ndim != 2:
        raise ValueError("Use one series or a period-by-asset matrix")
    limits.bounded_int(sample.shape[1], "assets", limits.MAX_PANEL_SYMBOLS)
    return sample


def _alternatives(mu, cov, cap):
    sigma = np.sqrt(cov.diagonal())
    corr = (cov / np.outer(sigma, sigma)).clip(-1, 1)
    handcrafted = handcraft(corr)
    rows = {}
    for label, risk in (("equal_vol", np.ones(len(mu))), ("handcrafted", handcrafted["weights"])):
        raw = risk / sigma
        rows[label] = describe(raw / raw.sum() * min(cap, 1.0), mu, cov)
    return rows, handcrafted["warnings"]


def scenario(kind, data):
    period = data.get("period", "daily")
    if period not in ("daily", "weekly", "monthly", "annual"):
        raise ValueError("Use one daily, weekly, monthly or annual period for every input")
    allowed = {"period", "returns", "train_bars", "cap"}
    if kind == "leverage":
        allowed.update({"weights", "budget", "points", "draws", "horizon", "seed"})
    else:
        allowed.update({"means", "covariance", "half", "long_only"})
    if data.keys() - allowed:
        raise ValueError("Unknown risk scenario field")
    report = {"period": period, "basis": "net excess", "train_bars": None}
    if "returns" in data:
        if {"means", "covariance"} & data.keys():
            raise ValueError("Use returns or assumed moments, not both")
        sample = training(data)
        report.update(train_bars=len(sample), excluded=len(data["returns"]) - len(sample))
        if kind == "leverage":
            weights = finite_array(data.get("weights", [1.0]), "candidate weights")
            if weights.shape != (sample.shape[1],) or not np.isclose(
                abs(weights).sum(), 1.0, rtol=0, atol=1e-10
            ):
                raise ValueError("Supply one weight per asset with unit gross exposure")
            settings = {
                k: data[k] for k in ("cap", "budget", "points", "draws", "horizon", "seed") if k in data
            }
            return {**report, "weights": weights.tolist(), **growth(sample @ weights, **settings)}
        mu = sample.mean(axis=0)
        cov = np.atleast_2d(np.cov(sample, rowvar=False, ddof=1))
    else:
        if kind == "leverage" or "train_bars" in data:
            raise ValueError("Historical scenarios need net excess returns")
        mu = finite_array(data.get("means"), "net excess means")
        cov = finite_array(data.get("covariance"), "covariance")

    cap = data.get("cap", 1.0)
    result = solve(mu, cov, cap, data.get("long_only", True), data.get("half", False))
    warnings = ["Scenario only. Mean and covariance errors can materially change the allocation."]
    if result["ridge"]:
        warnings.append("Ill-conditioned covariance: diagonal ridge applied to both Kelly solutions.")
    if kind == "allocate":
        result["alternatives"], notes = _alternatives(mu, cov, cap)
        warnings.extend(notes)
    return {**report, **result, "means": mu.tolist(), "covariance": cov.tolist(), "warnings": warnings}
