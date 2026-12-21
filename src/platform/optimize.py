"""Parameter grid search and walk-forward validation."""

from __future__ import annotations

import itertools
import math
from copy import deepcopy
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from ..backtest_engine import run_backtest
from ..performance import calculate_metrics
from . import limits
from .dsl import validate_spec
from .dsl_strategy import DSLStrategy
from .risk import RiskConfig
from .sizing import CadenceError


def _score_metrics(metrics, result) -> Dict[str, float]:
    return {
        "total_return_pct": float(result.total_return_pct),
        "sharpe_ratio": float(getattr(metrics, "sharpe_ratio", 0) or 0),
        "max_drawdown_pct": float(getattr(metrics, "max_drawdown_pct", 0) or 0),
        "win_rate": float(getattr(metrics, "win_rate", 0) or 0),
        "total_trades": int(getattr(metrics, "total_trades", len(result.trades))),
        "final_value": float(result.final_value),
    }


def _apply_param_overrides(spec: Dict[str, Any], overrides: Dict[str, Any]) -> Dict[str, Any]:
    """
    overrides keys like:
      indicators.rsi.period = 14
      or flat { "rsi.period": 14, "fast_ma.period": 10 }
    """
    out = deepcopy(spec)
    inds = out.get("indicators") or []
    by_id = {i.get("id"): i for i in inds}
    for key, value in overrides.items():
        if "." in key:
            iid, param = key.split(".", 1)
        else:
            continue
        if iid in by_id:
            by_id[iid].setdefault("params", {})[param] = value
    out["indicators"] = list(by_id.values()) if by_id else inds
    return validate_spec(out)


def expand_grid(param_grid: Dict[str, List[Any]]) -> List[Dict[str, Any]]:
    if not param_grid:
        return [{}]
    if not isinstance(param_grid, dict):
        raise ValueError("param_grid must be an object")
    keys = list(param_grid.keys())
    values = [param_grid[k] if isinstance(param_grid[k], list) else [param_grid[k]] for k in keys]
    limits.bounded_int(math.prod(map(len, values)), "grid size", limits.MAX_GRID)
    return [dict(zip(keys, combo)) for combo in itertools.product(*values)]


@limits.bounded
def run_grid_search(
    df: pd.DataFrame,
    base_spec: Dict[str, Any],
    param_grid: Dict[str, List[Any]],
    *,
    initial_capital: float = 100000,
    commission: float = 0.001,
    objective: str = "sharpe_ratio",
    max_candidates: int = limits.MAX_GRID,
    cadence_meta: Optional[Dict[str, Any]] = None,
    request_timeframe: Optional[str] = None,
) -> Dict[str, Any]:
    base_spec = validate_spec(base_spec)
    combos = expand_grid(param_grid)
    max_candidates = limits.bounded_int(max_candidates, "max_candidates", limits.MAX_GRID)
    limits.bounded_int(len(combos), "grid size", max_candidates)
    limits.check_work(len(df), len(combos))
    results: List[Dict[str, Any]] = []

    for overrides in combos:
        limits.remaining()
        try:
            spec = _apply_param_overrides(base_spec, overrides) if overrides else deepcopy(base_spec)
            risk = RiskConfig.from_spec(spec)
            risk.bind_frame_cadence(
                df, spec=spec, meta=cadence_meta, request_timeframe=request_timeframe
            )
            strategy = DSLStrategy(spec=spec)
            bt = run_backtest(
                df,
                strategy,
                initial_capital=initial_capital,
                commission=commission,
                risk=risk,
            )
            metrics = calculate_metrics(bt)
            score = _score_metrics(metrics, bt)
            results.append({
                "params": overrides,
                "spec_name": spec.get("name"),
                "metrics": score,
                "objective_value": score.get(objective, score["sharpe_ratio"]),
            })
        except CadenceError:
            raise
        except Exception as e:
            results.append({
                "params": overrides,
                "error": str(e),
                "objective_value": float("-inf"),
            })

    results.sort(key=lambda r: r.get("objective_value", float("-inf")), reverse=True)
    best = results[0] if results else None
    best_spec = None
    if best and "error" not in best:
        best_spec = _apply_param_overrides(base_spec, best["params"]) if best["params"] else base_spec

    return {
        "objective": objective,
        "candidates_tested": len(combos),
        "results": results,
        "best": best,
        "best_spec": best_spec,
    }


@limits.bounded
def walk_forward(
    df: pd.DataFrame,
    spec: Dict[str, Any],
    *,
    n_windows: int = 4,
    train_ratio: float = 0.7,
    mode: str = "rolling",  # rolling | anchored
    param_grid: Optional[Dict[str, List[Any]]] = None,
    initial_capital: float = 100000,
    commission: float = 0.001,
    objective: str = "sharpe_ratio",
    cadence_meta: Optional[Dict[str, Any]] = None,
    request_timeframe: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Split series into windows. Optionally optimize on train, always evaluate on OOS.
    """
    spec = validate_spec(spec)
    n = len(df)
    if n < 50:
        raise limits.InsufficientData("Need at least 50 bars for walk-forward")
    n_windows = max(2, limits.bounded_int(n_windows, "n_windows", limits.MAX_FOLDS))
    window_size = n // n_windows
    if window_size < 20:
        raise limits.InsufficientData("Windows too small; reduce n_windows or use more data")

    candidates = len(expand_grid(param_grid)) if param_grid else 0
    bounds = []
    for i in range(n_windows - 1):
        if mode == "anchored":
            train_start = 0
            train_end = int((i + 1) * window_size * train_ratio) + window_size
            test_start = train_end
            test_end = min(n, test_start + window_size)
        else:
            # rolling: each fold uses a contiguous block, split train/test inside
            # Use: train = bars before test window, test = next window
            test_start = (i + 1) * window_size
            test_end = min(n, (i + 2) * window_size)
            train_start = max(0, test_start - window_size)
            train_end = test_start

        if test_end - test_start < 10 or train_end - train_start < 20:
            continue
        bounds.append((i, train_start, train_end, test_start, test_end))

    limits.check_work(sum((b - a) * (1 + candidates) + (d - c) for _, a, b, c, d in bounds))
    windows: List[Dict[str, Any]] = []
    for i, train_start, train_end, test_start, test_end in bounds:
        limits.remaining()
        train_df = df.iloc[train_start:train_end].reset_index(drop=True)
        test_df = df.iloc[test_start:test_end].reset_index(drop=True)

        used_spec = deepcopy(spec)
        opt_summary = None
        if param_grid:
            opt = run_grid_search(
                train_df,
                spec,
                param_grid,
                initial_capital=initial_capital,
                commission=commission,
                objective=objective,
                max_candidates=limits.MAX_GRID,
                cadence_meta=cadence_meta,
                request_timeframe=request_timeframe,
            )
            opt_summary = {
                "best": opt.get("best"),
                "candidates_tested": opt.get("candidates_tested"),
            }
            if opt.get("best_spec"):
                used_spec = opt["best_spec"]

        risk = RiskConfig.from_spec(used_spec)
        strategy = DSLStrategy(spec=used_spec)
        risk.bind_frame_cadence(
            train_df, spec=used_spec, meta=cadence_meta, request_timeframe=request_timeframe
        )
        is_bt = run_backtest(train_df, strategy, initial_capital=initial_capital, commission=commission, risk=risk)
        risk.bind_frame_cadence(
            test_df, spec=used_spec, meta=cadence_meta, request_timeframe=request_timeframe
        )
        oos_bt = run_backtest(test_df, DSLStrategy(spec=used_spec), initial_capital=initial_capital, commission=commission, risk=risk)
        is_m = calculate_metrics(is_bt)
        oos_m = calculate_metrics(oos_bt)

        windows.append({
            "window": i + 1,
            "mode": mode,
            "train": {"start": train_start, "end": train_end, "bars": len(train_df)},
            "test": {"start": test_start, "end": test_end, "bars": len(test_df)},
            "in_sample": _score_metrics(is_m, is_bt),
            "out_of_sample": _score_metrics(oos_m, oos_bt),
            "optimization": opt_summary,
            "spec_used": used_spec,
        })

    if not windows:
        raise ValueError("Could not build walk-forward windows")

    oos_sharpes = [w["out_of_sample"]["sharpe_ratio"] for w in windows]
    oos_returns = [w["out_of_sample"]["total_return_pct"] for w in windows]
    summary = {
        "windows": len(windows),
        "avg_oos_sharpe": sum(oos_sharpes) / len(oos_sharpes),
        "avg_oos_return_pct": sum(oos_returns) / len(oos_returns),
        "positive_oos_windows": sum(1 for r in oos_returns if r > 0),
    }
    return {"mode": mode, "summary": summary, "windows": windows}
