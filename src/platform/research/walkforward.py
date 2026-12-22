"""Walk forward on development data only. Bounds are half-open bar indices."""

import math

from ...backtest_engine import run_backtest
from .. import limits
from ..dsl import validate_spec
from ..dsl_strategy import DSLStrategy
from ..optimize import _apply_param_overrides, expand_grid
from ..risk import RiskConfig
from ..sizing import CadenceError
from .objectives import OBJECTIVES, score


def fold_ranges(n, train, folds, mode, *, legacy=False):
    folds = limits.bounded_int(folds, "folds", limits.MAX_FOLDS)
    train = limits.bounded_int(train, "train_bars", limits.MAX_PANEL_BARS)
    if mode not in ("rolling", "anchored", "expanding"):
        raise ValueError("Expected rolling or expanding windows")
    if train < (20 if legacy else 252) or n - train < folds * 10:
        raise limits.InsufficientData("Insufficient history for training and 10 or more test bars per fold")
    edges = [train + j * (n - train) // folds for j in range(folds+1)]
    return [(a-train if mode == "rolling" else 0, a, b) for a, b in zip(edges, edges[1:])]


def evaluate(frame, spec, *, warmup=0, initial_capital=100000., commission=.001,
             slippage=.0005, half_spread=None, cadence_meta=None, request_timeframe=None,
             liquidate=True, strategy=None):
    if not math.isfinite(initial_capital) or initial_capital <= 0 or not 0 <= commission < 1:
        raise ValueError("Invalid capital or commission")
    risk = RiskConfig.from_spec(spec)
    if half_spread is not None:
        risk.half_spread = float(half_spread)
    if not (0 <= slippage < 1 and 0 <= risk.half_spread < 1 - slippage):
        raise ValueError("Invalid spread or slippage")
    risk.bind_frame_cadence(frame, spec=spec, meta=cadence_meta, request_timeframe=request_timeframe)
    limits.remaining()
    return run_backtest(frame, strategy or DSLStrategy(spec), risk=risk, initial_capital=initial_capital,
                        commission=commission, slippage=slippage, warmup=warmup, liquidate=liquidate)


def _interval(df, start, end):
    return {"start": start, "end": end, "bars": end-start,
            "first_date": str(df.date.iat[start]), "last_date": str(df.date.iat[end-1])}


def validate_grid(spec, grid):
    if grid is not None and not isinstance(grid, dict):
        raise ValueError("param_grid must be an object")
    types = {ind["id"]: ind["type"] for ind in spec["indicators"]}
    seen = set()
    for key in grid or {}:
        ident, _, param = key.removeprefix("indicators.").partition(".")
        kind = types.get(ident)
        allowed = {"macd": {"fast", "slow", "signal"}, "bollinger": {"period", "std_dev"},
                   "obv": set(), "vwap": set()}.get(kind, {"period"})
        if not kind or param not in allowed or (ident, param) in seen:
            raise ValueError(f"Invalid or repeated indicator parameter: {key}")
        seen.add((ident, param))


def run_folds(df, spec, *, folds=3, train_bars=252, mode="rolling", param_grid=None,
              objective="net_sr", penalty=1., legacy=False, record=None, **execution):
    spec = validate_spec(spec)
    ranges = fold_ranges(len(df), train_bars, folds, mode, legacy=legacy)
    combos = expand_grid(param_grid)
    # Indicator warm-up on test still counts toward synchronous work.
    limits.check_work(sum((b-a)*len(combos) + (c-a) for a, b, c in ranges))
    if objective not in OBJECTIVES or not math.isfinite(penalty) or penalty < 0:
        raise ValueError("Invalid objective or penalty")
    if not legacy:
        validate_grid(spec, param_grid)

    capital = float(execution.get("initial_capital", 100000))
    start_capital = capital
    windows, curve = [], []
    for fold, (a, b, c) in enumerate(ranges, start=1):
        train = df.iloc[a:b].reset_index(drop=True)
        best = None
        for params in combos:
            row = {"params": params, "objective_value": None, "fold": fold}
            try:
                candidate = _apply_param_overrides(spec, params)
                fitted = evaluate(train, candidate, **execution)
                metrics, value = score(fitted, objective, penalty)
                row.update(metrics=metrics, objective_value=value)
                if value is None and len(combos) > 1 and not legacy:
                    row["error"] = "Objective undefined on this training fold"
                elif best is None or (value is not None and (
                        best["objective_value"] is None or value > best["objective_value"])):
                    best, selected = row, candidate
            except CadenceError:
                raise
            except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
                row["error"] = str(exc)
            if record:
                record(row)
        if best is None:
            raise limits.InsufficientData(f"No valid training candidate for fold {fold}")

        test = evaluate(df.iloc[a:c].reset_index(drop=True), selected, warmup=b-a,
                        **{**execution, "initial_capital": capital})
        oos, oos_score = score(test, objective, penalty)
        capital = test.final_value
        curve.extend({"date": str(p.date), "equity": p.equity, "fold": fold}
                     for p in test.equity_curve.itertuples())
        prior = best["objective_value"]
        degradation = ((prior-oos_score)/abs(prior)
                       if prior is not None and abs(prior) > 1e-12 and oos_score is not None else None)
        windows.append({
            "window": fold, "mode": mode, "train": _interval(df, a, b), "test": _interval(df, b, c),
            "spec_used": selected, "in_sample": best["metrics"], "out_of_sample": oos,
            "optimization": {"best": best, "candidates_tested": len(combos)}, "degradation": degradation,
        })
    sharpes = [w["out_of_sample"]["net_sr"] for w in windows if w["out_of_sample"]["net_sr"] is not None]
    returns = [w["out_of_sample"]["total_return_pct"] for w in windows]
    return {
        "mode": mode, "objective": objective, "windows": windows, "stitched_equity": curve,
        "summary": {"windows": len(windows), "avg_oos_sharpe": sum(sharpes)/len(sharpes) if sharpes else None,
                    "avg_oos_return_pct": sum(returns)/len(returns),
                    "positive_oos_windows": sum(r > 0 for r in returns),
                    "stitched_return_pct": 100*(capital/start_capital-1), "final_value": capital},
    }
