"""Capped forecasts, expanding prior pair observations and unrounded diversification."""

from dataclasses import dataclass
import math

import numpy as np
import pandas as pd

from .. import limits
from ..sizing import MAX_IDM
from .handcraft import correlations, handcraft
from .scaling import calibrate


MIN_PAIRS = 30


def _weights(values, n):
    weights = np.asarray(values)
    if (weights.shape != (n,) or weights.dtype.kind not in "iuf" or not np.isfinite(weights).all()
            or (weights < 0).any() or not math.isclose(weights.sum(), 1., abs_tol=1e-9)):
        raise ValueError("Weights must be nonnegative, finite and sum to one")
    return weights.astype(float)


def diversification_multiplier(weights, corr):
    h = correlations(corr)
    w = _weights(weights, len(h))
    return float(np.clip(1 / np.sqrt(w @ h @ w), 1., MAX_IDM))


def handcraft_preview(corr, *, forecasts=None, account=None, **settings):
    """Explain a static correlation scenario separately from the historical fit clock."""
    from .engine import target_position

    report = handcraft(corr, **settings)
    weights = report["weights"]
    report["fdm"] = diversification_multiplier(weights, corr)
    if forecasts is not None:
        values = np.asarray(forecasts)
        if (values.shape != (len(weights),) or values.dtype.kind not in "iuf"
                or not np.isfinite(values).all()):
            raise ValueError("Expected one finite forecast per rule")
        report["combined"] = float(np.clip(np.clip(values, -20.,20.) @ weights * report["fdm"], -20.,20.))
    if account is not None:
        if forecasts is None or not isinstance(account, dict):
            raise ValueError("A target preview needs forecasts and an account scenario")
        report["target"] = target_position(forecast=report["combined"], **account)
    return report


class _PriorPairs:
    """Pairwise complete statistics, centered within instrument before pooling."""

    def __init__(self, symbols, n):
        self.n = n
        self.count, self.total, self.squares, self.products = np.zeros((4, symbols, n, n))

    def update(self, values):
        valid = np.isfinite(values)
        x = np.where(valid, values, 0.)
        observed = valid[:, :, None] & valid[:, None, :]
        self.count += observed
        self.total += observed * x[:, :, None]
        self.squares += observed * x[:, :, None]**2
        self.products += x[:, :, None] * x[:, None, :]

    def estimate(self):
        if self.n == 1:
            return np.eye(1)
        pairs = np.triu_indices(self.n, 1)
        if (self.count.sum(axis=0)[pairs] < MIN_PAIRS).any():
            return None
        means = self.total / np.maximum(1, self.count)
        ss = (self.squares - self.total*means).sum(axis=0)
        if (ss[pairs] <= 1e-9).any() or (ss.T[pairs] <= 1e-9).any():
            return None
        cov = (self.products - self.total*means.transpose(0,2,1)).sum(axis=0)
        h = np.eye(self.n)
        h[pairs] = (cov[pairs]/np.sqrt(ss[pairs]*ss.T[pairs])).clip(-1.,1.)
        h[(pairs[1], pairs[0])] = h[pairs]
        return h


@dataclass
class Combined:
    combined: pd.DataFrame
    weights: pd.DataFrame
    fdm: pd.Series
    rules: dict
    fits: list

    def detail(self, symbol, i):
        return dict(as_of=self.combined.index[i], combined=self.combined[symbol].iat[i],
                    fdm=self.fdm.iat[i], fit=self.fits[i], weights=self.weights.iloc[i].to_dict(),
                    rules={key: batch.detail(symbol, i) for key, batch in self.rules.items()})


def combination_settings(config):
    if not isinstance(config, dict) or config.keys() - {"rules", "weights_method", "fdm", "cap", "vol_span"}:
        raise ValueError("Unknown forecast settings or units")
    rules = config.get("rules")
    if not isinstance(rules, list) or not rules or not all(isinstance(r, dict) for r in rules):
        raise ValueError("Provide one or more forecast rules")
    n = limits.bounded_int(len(rules), "rules", limits.MAX_GRID)
    ids = [r.get("id", f"{r.get('type')}_{i+1}") for i,r in enumerate(rules)]
    if any(not isinstance(k, str) or not k.strip() for k in ids) or len(set(ids)) != n:
        raise ValueError("Expected unique rule identifiers")
    mode = config.get("weights_method", "equal")
    if mode not in ("equal", "explicit", "handcrafted") or config.get("cap", 20) != 20:
        raise ValueError("Use equal, explicit or handcrafted weights and a cap of 20")
    fdm = config.get("fdm", "auto")
    if fdm != "auto" and (type(fdm) not in (int, float) or not 1 <= fdm <= MAX_IDM):
        raise ValueError("FDM must be auto or between 1 and 2.5")
    fixed = (_weights([r.get("weight") for r in rules], n) if mode == "explicit"
             else np.full(n, 1/n))
    return ids, mode, fdm, fixed


def combine(panel, config):
    ids, mode, fdm, fixed = combination_settings(config)
    rules = config["rules"]
    n = len(ids)
    limits.check_work(n, n, len(panel.index), len(panel.symbols))
    batches = {key: calibrate(panel, rule, vol_span=config.get("vol_span", 36))
               for key, rule in zip(ids, rules)}
    cube = np.stack([b.capped.to_numpy() for b in batches.values()], axis=-1)
    prior = _PriorPairs(len(panel.symbols), n)
    weights, multipliers, forecasts, fits = [], [], [], []
    for i, values in enumerate(cube):
        limits.remaining()
        h = prior.estimate()
        w = fixed
        warnings = []
        if h is None and (mode == "handcrafted" or fdm == "auto"):
            warnings.append("Need 30 prior paired observations and nonconstant rules; "
                            "using equal weights for handcraft and 1 for automatic FDM.")
        if h is not None and mode == "handcrafted":
            fit = handcraft(h)
            w = np.array(fit["weights"])
            warnings.extend(fit["warnings"])
        elif h is not None and np.any(np.triu(h, 1) > .95):
            warnings.append("Correlation above 0.95: check for redundant exposures.")
        multiplier = fdm
        if fdm == "auto":
            multiplier = 1. if h is None else diversification_multiplier(w, h)
        fits.append(dict(through=panel.index[i-1] if i else None,
                         correlations=None if h is None else h.tolist(), warnings=warnings))
        weights.append(w)
        multipliers.append(multiplier)
        # Never redistribute a missing rule's weight to surviving inputs.
        forecasts.append(np.clip(values[:,w>0] @ w[w>0] * multiplier, -20., 20.))
        prior.update(values)
    return Combined(pd.DataFrame(forecasts, index=panel.index, columns=panel.symbols),
                    pd.DataFrame(weights, index=panel.index, columns=ids),
                    pd.Series(multipliers, index=panel.index), batches, fits)
