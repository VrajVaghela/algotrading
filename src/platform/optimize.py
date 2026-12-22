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
        key = key.removeprefix("indicators.")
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
    record=None,
    initial_capital: float = 100000,
    commission: float = 0.001,
    objective: str = "sharpe_ratio",
    cadence_meta: Optional[Dict[str, Any]] = None,
    request_timeframe: Optional[str] = None,
) -> Dict[str, Any]:
    """Legacy window count includes the initial training window."""
    from .research.walkforward import run_folds
    if len(df) < 50:
        raise limits.InsufficientData("Need at least 50 bars for walk-forward")
    n_windows = limits.bounded_int(n_windows, "n_windows", limits.MAX_FOLDS)
    if n_windows < 2 or not 0 < train_ratio < 1:
        raise ValueError("Use at least two windows and a train_ratio between 0 and 1")
    RiskConfig.from_spec(spec).bind_frame_cadence(
        df, meta=cadence_meta, request_timeframe=request_timeframe, spec=spec)
    return run_folds(df, spec, folds=n_windows-1, train_bars=int(len(df)*train_ratio),
                     mode=mode, param_grid=param_grid, legacy=True, objective=objective, record=record,
                     initial_capital=initial_capital, commission=commission,
                     cadence_meta=cadence_meta, request_timeframe=request_timeframe)
