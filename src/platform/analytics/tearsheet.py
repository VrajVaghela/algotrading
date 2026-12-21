"""Build reports from marks and actual fill sizes, never by resizing a second run."""

import numpy as np
import pandas as pd

from .costs_india import cost_sr_units
from .metrics import benchmark_metrics, daily_rate, drawdowns, risk_metrics, rolling_sharpe, turnover


def _dates(values):
    dates = pd.DatetimeIndex(pd.to_datetime(values))
    if dates.tz is not None:
        dates = dates.tz_convert("Asia/Kolkata").tz_localize(None)
    return dates.normalize()


def daily_marks(frame):
    if frame.empty:
        raise ValueError("Equity history is empty")
    dates = _dates(frame.date)
    if not dates.is_monotonic_increasing or dates.hasnans:
        raise ValueError("Expected chronological equity marks")
    return frame.set_index(dates).loc[~dates.duplicated(keep="last")]


def _returns(equity, initial):
    if initial <= 0 or not np.isfinite(initial) or not np.isfinite(equity).all():
        raise ValueError("Invalid initial capital or equity marks")
    prior = equity.shift(1, fill_value=initial)
    if (prior <= 0).any():
        raise ValueError("Cannot measure returns after capital exhaustion")
    return equity / prior - 1


def _net_equity(marks, fills):
    equity = marks.equity.astype(float).copy()
    if fills and fills[-1].get("action") == "EOD_FLAT":
        equity.iloc[-1] = fills[-1]["equity"]
    return equity


def _risk(equity, r, initial, annual_rate, financing):
    return {**risk_metrics(r, annual_rate, financing),
            **drawdowns(pd.concat([pd.Series([initial]), equity], ignore_index=True))}


def summary(frame, initial, *, fills=None, annual_rate=.05, financing="funded"):
    equity = _net_equity(daily_marks(frame), fills)
    return _risk(equity, _returns(equity, initial), initial, annual_rate, financing)


def _calendar(returns, period):
    values = (1 + returns).groupby(returns.index.to_period(period)).prod() - 1
    return {str(k): float(v) for k, v in values.items()}, float((values > 0).mean())


def _fill_series(marks, fills):
    costs = pd.Series(0., index=marks.index)
    traded = 0.
    if fills:
        dates = _dates([f["date"] for f in fills])
        for day, fill in zip(dates, fills):
            if day not in costs.index or "costs" not in fill or "quantity" not in fill:
                return None, None
            costs.loc[day] += sum(fill["costs"].values())
            traded += abs(fill["quantity"])
    return costs, traded


def build_tearsheet(result, *, initial_capital=None, fills=None, benchmark=None, annual_rate=None,
                    financing="funded", rate_as_of=None, daily_icv=None, meta=None):
    """Daily returns include the move from initial capital to the first mark."""
    meta = meta or {}
    if isinstance(result, pd.DataFrame):
        frame = result
    else:
        frame, initial_capital, fills = result.equity_curve, result.initial_capital, result.fills
        meta = {"fill": result.strategy_params.get("fill", "unknown"),
                "execution_warnings": result.strategy_params.get("warnings", []), **meta}
    marks = daily_marks(frame)
    initial = float(initial_capital)
    annual = .05 if annual_rate is None else float(annual_rate)
    rate = daily_rate(annual, financing)
    if rate_as_of is not None and _dates([rate_as_of])[0] > marks.index[0]:
        raise ValueError("Cash rate must be known at the start of the report")
    equity = _net_equity(marks, fills)
    r = _returns(equity, initial)
    risk = _risk(equity, r, initial, annual, financing)
    monthly, month_hit = _calendar(r, "M")
    yearly, year_hit = _calendar(r, "Y")
    warnings = list(meta.get("warnings") or []) + list(meta.get("execution_warnings") or [])
    if len(r) < 3 * 252:
        warnings.append("Less than three trading years of observations.")
    if abs(risk["skew"] or 0) > 1:
        warnings.append("Large return skew: Sharpe alone can obscure tail risk.")
    if annual_rate is None and financing == "funded":
        warnings.append("Assumed 5% annual INR cash rate, not a historical rate series.")
    warnings.append(f"Price basis: {meta.get('basis', 'unknown')}. Check survivorship and data revisions.")
    warnings.append(f"Fill timing: {meta.get('fill', 'unknown')}.")
    comparison = None
    if benchmark is not None:
        # Reindex prices first: a missing observation cannot create a synthetic daily return.
        closes = daily_marks(benchmark).close.reindex(r.index)
        comparison = benchmark_metrics(r, closes.pct_change(fill_method=None), rate)
    costs, traded = _fill_series(marks, fills)
    gross = gross_risk = None
    annual_turnover = drag = trip_sr = None
    if costs is not None:
        gross = equity + costs.cumsum()
        gross_risk = risk_metrics(_returns(gross, initial), annual, financing)
        if {"position_value", "close"} <= set(frame.columns):
            held = (frame.position_value / frame.close).abs().mean()
            annual_turnover = turnover(traded, held, len(marks))
            if daily_icv is None:
                daily_icv = marks.close.diff().std()
            if traded and annual_turnover is not None and daily_icv > 0:
                trip_sr = cost_sr_units(2 * costs.sum() / traded, daily_icv)
                drag = annual_turnover * trip_sr
    else:
        warnings.append("Incomplete historical fill breakdown: matched gross unavailable.")
    daily = pd.DataFrame({"date": marks.index.strftime("%Y-%m-%d"), "equity": equity,
                          "return": r, "rolling_sharpe": rolling_sharpe(r, rate),
                          "drawdown_pct": 100 * (equity / equity.cummax().clip(lower=initial) - 1),
                          "gross_equity": gross, "costs": costs})
    symbol = meta.get("symbol") or "strategy"
    return {
        "version": 2, "risk": risk, "gross_risk": gross_risk, "initial_capital": initial,
        "rate": {"annual": annual, "daily_deduction": rate, "financing": financing,
                 "assumed": annual_rate is None, "as_of": rate_as_of or str(marks.index[0].date())},
        "monthly": monthly, "monthly_hit_rate": month_hit, "yearly": yearly, "yearly_hit_rate": year_hit,
        "benchmark": comparison, "warnings": list(dict.fromkeys(warnings)),
        "symbols": {symbol: {"turnover": annual_turnover, "round_trip_sr": trip_sr, "annual_sr_drag": drag}},
        "daily": daily.astype(object).where(daily.notna(), None).to_dict("records"),
    }
