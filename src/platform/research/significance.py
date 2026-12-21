"""Descriptive daily inference and seeded, simulated DSL nulls (ATS ch. 1)."""

import math

import numpy as np

from .. import limits
from ..analytics.metrics import EPS, YEAR, daily_rate
from ..analytics.tearsheet import daily_marks
from ..dsl import fill_timing
from ..dsl_strategy import DSLReplay, DSLStrategy
from ..risk import RiskConfig
from .walkforward import evaluate


SHRINKAGE = {"single_is": .25, "single_oos": .75, "bootstrap_is": .60,
             "bootstrap_oos": .75, "handcrafted_without_sr": .70, "handcrafted_with_sr": .65}


def one_sided(z):
    return math.erfc(z / math.sqrt(2)) / 2


def gaussian_test(excess):
    x = np.asarray(excess, dtype=float)
    if not np.isfinite(x).all() or x.ndim != 1:
        raise ValueError("Expected finite daily excess returns")
    n = len(x)
    std = x.std(ddof=1) if n > 1 else 0
    sr = float(x.mean() / std) if std > EPS else None
    z = sr * math.sqrt(n) if sr is not None else None
    annual = sr * math.sqrt(YEAR) if sr is not None else None
    return dict(n=n, daily_sr=sr, annual_sr=annual, z=z, p=one_sided(z) if z is not None else None,
                years=(2/annual)**2 if annual and annual > 0 else None)


def block_sample(x, length, rng):
    if length < 1 or length > len(x):
        raise ValueError("Block length must be within the daily history")
    starts = rng.integers(len(x)-length+1, size=math.ceil(len(x)/length))
    return np.asarray(x)[(starts[:, None] + np.arange(length)).ravel()[:len(x)]]


def bootstrap_sharpe_ci(excess, length, draws, seed):
    rng = np.random.default_rng(seed)
    samples = []
    for _ in range(draws):
        limits.remaining()
        value = gaussian_test(block_sample(excess, length, rng))["annual_sr"]
        if value is not None:
            samples.append(value)
    return dict(valid=len(samples), failed=draws-len(samples), block_length=length,
                ci95=np.quantile(samples, [.025, .975]).tolist() if samples else None,
                probability_nonpositive=float(np.mean(np.array(samples) <= 0)) if samples else None)


def relative_path(frame, rng):
    """Sample whole candle relatives to the prior close; preserve the first anchor."""
    fields = ["open", "high", "low", "close"]
    prices = frame[fields].to_numpy(dtype=float)
    if not np.isfinite(prices).all() or (prices <= 0).any():
        raise ValueError("Price resampling requires finite positive OHLC")
    ids = rng.integers(1, len(frame), size=len(frame)-1)
    ratios = prices[ids] / prices[ids-1, 3, None]
    prior = prices[0,3] * np.r_[1., np.cumprod(ratios[:-1,3])]
    path = frame.copy()
    path[fields] = np.vstack([prices[0], prior[:,None] * ratios])
    if "volume" in path:
        path["volume"] = frame.volume.to_numpy()[np.r_[0, ids]]
    return path


def null_summary(observed, samples):
    values = [v for v in samples if v is not None and np.isfinite(v)]
    hits = sum(v >= observed for v in values) if observed is not None else None
    return dict(valid=len(values), failed=len(samples)-len(values), exceedances=hits,
                p=(hits+1)/(len(values)+1) if values and hits is not None else None)


class _ScheduledReplay(DSLReplay):
    """Replace only decision times; sizing, fee budget and fills stay in the DSL book."""

    def _decide(self, row, risk_reason, closed):
        return self.schedule.get(self.engine._bar_iloc)

    def step(self, i):
        mark = super().step(i)
        if i == self.close_at:
            # Preserve the precommitted terminal close even if moved earlier.
            self.pending = {"action": self.close_side, "reason": "FOLD_END",
                            "decision_date": str(self.data.date.iat[i-1])}
            self._execute(self.data.date.iat[i], float(self.data.close.iat[i]), i)
            mark.update(equity=self.engine.cash, cash=self.engine.cash, position_value=0.)
        return mark


class _ScheduledStrategy(DSLStrategy):
    def prepare_replay(self, engine, df, state=None):
        replay = _ScheduledReplay(engine, df.copy(), self.spec, {})
        replay.schedule = self.schedule
        replay.close_at, replay.close_side = self.terminal
        return replay


def randomized_replay(frame, spec, observed, rng, **execution):
    pairs = list(zip(observed.fills[::2], observed.fills[1::2]))
    if not pairs:
        raise limits.InsufficientData("Entry randomization requires completed trades")
    lengths = [b["bar_index"] - a["bar_index"] for a, b in pairs]
    # Entry fill >= 1. After an exit, allow a new decision on the next bar,
    # never a fill on that same bar. Uniformly distribute the free bars.
    slack = len(frame) - sum(lengths) - 2*len(pairs)
    if slack < 0:
        raise ValueError("Cannot preserve exposure on this execution clock")
    separators = np.sort(rng.choice(slack+len(pairs), size=len(pairs), replace=False))
    gaps = np.diff(np.r_[-1, separators])-1
    strategy = _ScheduledStrategy(spec)
    strategy.schedule, strategy.terminal = {}, (None, None)
    decision = 0
    for gap, length, (entry, exit_) in zip(gaps, lengths, pairs):
        decision += int(gap)
        strategy.schedule[decision] = entry["action"]
        decision += length
        if exit_["reason"] == "FOLD_END":
            strategy.terminal = (decision+1, exit_["action"])
        else:
            strategy.schedule[decision] = exit_["action"]
        decision += 2
    simulated = evaluate(frame, spec, strategy=strategy, **execution)
    if len(simulated.fills) != len(observed.fills):
        raise ValueError("Random exposure was not executable")
    return simulated


def _excess(result, rate):
    equity = daily_marks(result.equity_curve).equity
    prior = equity.shift(1, fill_value=result.initial_capital)
    if (prior <= 0).any():
        raise ValueError("Capital exhausted before the final observation")
    return (equity/prior - 1 - rate).to_numpy()


def significance(frame, spec, *, draws=100, seed=0, block_length=5, nulls=None,
                 annual_rate=.05, financing="funded", **execution):
    nulls = ["bootstrap"] if nulls is None else nulls
    if (not isinstance(nulls, list) or any(n not in ("bootstrap", "prices", "entries") for n in nulls)
            or len(set(nulls)) != len(nulls)):
        raise ValueError("Choose distinct nulls from bootstrap, prices or entries")
    if type(seed) is not int or seed < 0:
        raise ValueError("Seed must be a non-negative integer")
    draws = limits.bounded_int(draws, "draws", limits.MAX_MC)
    limits.check_work(len(frame), 1 + len(nulls)*draws)
    if len(frame) < 2:
        raise limits.InsufficientData("Need more development history")
    if set(nulls) & {"prices", "entries"} and "tradable" in frame and not frame.tradable.all():
        raise ValueError("Simulation nulls require a fully tradable series")
    if "entries" in nulls:
        risk = RiskConfig.from_spec(spec)
        if (fill_timing(spec) == "same_close" or risk.sizing_mode not in ("percent_equity", "fixed_shares")
                or risk.max_drawdown_pct or risk.stop_loss_pct or risk.take_profit_pct):
            raise ValueError("Entry null requires next-bar fills, fixed/percent sizing and no risk exits")
    rate = daily_rate(float(annual_rate), financing)
    observed = evaluate(frame, spec, **execution)
    excess = _excess(observed, rate)
    if len(excess) < 2:
        raise limits.InsufficientData("Need at least two daily observations")
    gaussian = gaussian_test(excess)
    annual = gaussian["annual_sr"]
    simulations = {}
    streams = dict(zip(("bootstrap", "prices", "entries"), np.random.SeedSequence(seed).spawn(3)))
    for name in nulls:
        if name == "bootstrap":
            length = limits.bounded_int(block_length, "block_length", limits.MAX_PANEL_BARS)
            simulations[name] = bootstrap_sharpe_ci(excess, length, draws, streams[name])
            continue
        samples = []
        rng = np.random.default_rng(streams[name])
        for _ in range(draws):
            limits.remaining()
            try:
                result = (evaluate(relative_path(frame, rng), spec, **execution) if name == "prices"
                          else randomized_replay(frame, spec, observed, rng, **execution))
                samples.append(gaussian_test(_excess(result, rate))["annual_sr"])
            except (ArithmeticError, ValueError):
                samples.append(None)
        simulations[name] = null_summary(annual, samples)
    assumptions = ["One-sided Gaussian test assumes IID daily excess returns. Dependence and selection distort p-values.",
                   "Carver Table 14 factors are heuristics, not guaranteed future returns.",
                   *observed.strategy_params["warnings"]]
    if "prices" in nulls:
        assumptions.append("Empirical IID relative OHLCV resampling; not exact Pearson moment matching.")
    if "entries" in nulls:
        assumptions.append("Random gaps preserve trade sides and durations; sizing and trading costs are recomputed.")
    if "bootstrap" in nulls:
        assumptions.append("Moving blocks of daily excess returns; percentile intervals depend on block length.")
    return dict(gaussian=gaussian, simulations=simulations, seed=seed, draws=draws,
                financing=financing, daily_deduction=rate, assumptions=assumptions,
                shrinkage={k: dict(factor=v, annual_sr=annual*v if annual is not None else None)
                           for k, v in SHRINKAGE.items()})
