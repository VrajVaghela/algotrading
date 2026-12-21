"""Seeded research fixtures. Inputs are per step unless annualized explicitly."""

import numpy as np

from .. import limits


def _innovations(n, sigma, seed):
    n = limits.bounded_int(n, "observations", limits.MAX_PANEL_BARS)
    return np.random.default_rng(seed).normal(0, sigma, n - 1)


def random_walk(n, *, initial=100., sigma=1., seed=0):
    return initial + np.r_[0., _innovations(n, sigma, seed)].cumsum()


def trend(n, *, initial=100., slope=.25, sigma=.1, seed=0):
    path = random_walk(n, initial=initial, sigma=sigma, seed=seed)
    return path + slope * np.arange(len(path))


def ou_process(n, *, theta=.05, mu=0., initial=0., sigma=1., seed=0):
    """Euler step with unit interval; continuous approximation HL = log(2)/theta."""
    noise = _innovations(n, sigma, seed)
    path = np.empty(len(noise) + 1)
    path[0] = initial
    for i, shock in enumerate(noise):
        path[i+1] = path[i] + theta * (mu - path[i]) + shock
    return path


def cointegrated_pair(n, *, beta=1., theta=.05, sigma=1., seed=0):
    """Columns X and Y; Y − beta X is an independent OU spread."""
    common, spread = np.random.SeedSequence(seed).spawn(2)
    x = random_walk(n, seed=common)
    y = beta * x + ou_process(n, theta=theta, sigma=sigma, seed=spread)
    return np.column_stack((x, y))


def gbm_panel(n, *, n_symbols=3, initial=100., drift=.08, volatility=.2, seed=0):
    """Independent daily GBM columns; annual drift and volatility, 252 steps/year."""
    count = limits.bounded_int(n_symbols, "symbols", limits.MAX_PANEL_SYMBOLS)
    columns = []
    for stream in np.random.SeedSequence(seed).spawn(count):
        noise = _innovations(n, volatility / np.sqrt(252), stream)
        increments = (drift - volatility**2 / 2) / 252 + noise
        columns.append(initial * np.exp(np.r_[0., increments].cumsum()))
    return np.column_stack(columns)
