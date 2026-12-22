"""Daily marked-equity analytics. Returns and annual rates are fractions."""

import math

import numpy as np
import pandas as pd


YEAR = 252
EPS = 1e-12


def daily_rate(annual_rate, financing):
    if not math.isfinite(annual_rate) or not 0 <= annual_rate <= 1:
        raise ValueError("annual_rate must be an INR fraction between 0 and 1")
    if financing == "funded":
        return annual_rate / YEAR
    if financing in ("intraday", "self_financing_ex_interest"):
        return 0.
    raise ValueError("Expected funded, intraday or self_financing_ex_interest financing")


def drawdowns(equity):
    peak = equity.cummax()
    dd = (equity / peak - 1) * 100
    underwater = dd.lt(0)
    streak = underwater.groupby((~underwater).cumsum()).cumsum()
    return {"max_drawdown_pct": float(dd.min()), "max_drawdown": float((equity - peak).min()),
            "longest_underwater": int(streak.max())}


def risk_metrics(returns, annual_rate=.05, financing="funded"):
    excess = returns - daily_rate(annual_rate, financing)
    std = excess.std()
    downside = np.sqrt(excess.clip(upper=0).pow(2).mean())
    low, high = returns.quantile([.05, .95]).values
    growth = (1 + returns).prod()
    with np.errstate(over="ignore", invalid="ignore"):
        cagr = np.power(growth, YEAR / len(returns)) - 1 if growth >= 0 else None
    return {
        "sharpe": np.sqrt(YEAR) * excess.mean() / std if std > EPS else None,
        "sortino": np.sqrt(YEAR) * excess.mean() / downside if downside > EPS else None,
        "volatility": std * np.sqrt(YEAR) if len(returns) > 1 else None,
        "cagr": cagr if cagr is not None and np.isfinite(cagr) else None,
        "skew": returns.skew() if len(returns) >= 3 and std > EPS else None,
        "excess_kurtosis": returns.kurt() if len(returns) >= 4 and std > EPS else None,
        "tail_ratio": abs(high / low) if abs(low) > EPS else None,
    }


def rolling_sharpe(returns, rate, window=126):
    excess = (returns - rate).rolling(window)
    std = excess.std()
    return np.sqrt(YEAR) * excess.mean() / std.where(std > EPS)


def benchmark_metrics(returns, benchmark, rate):
    matched = pd.concat([returns, benchmark], axis=1, join="inner").dropna()
    if len(matched) < 2:
        return None
    r, b = matched.iloc[:, 0], matched.iloc[:, 1]
    if b.std() <= EPS:
        return None
    beta = r.cov(b) / b.var()
    active = r - b
    te = active.std() * np.sqrt(YEAR)
    return {"observations": len(r), "beta": beta, "correlation": r.corr(b) if r.std() > EPS else None,
            "alpha": YEAR * ((r - rate).mean() - beta * (b - rate).mean()),
            "tracking_error": te, "information_ratio": YEAR * active.mean() / te if te > EPS else None}


def turnover(absolute_blocks_filled, mean_absolute_blocks_held, days):
    if mean_absolute_blocks_held <= 0 or days <= 0:
        return None
    return absolute_blocks_filled * YEAR / (days * 2 * mean_absolute_blocks_held)
