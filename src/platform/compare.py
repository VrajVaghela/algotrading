"""Side-by-side strategy comparison."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pandas as pd

from ..backtest_engine import run_backtest
from ..performance import calculate_metrics
from . import limits
from .dsl import validate_spec
from .dsl_strategy import DSLStrategy
from .library import get_builtin
from .risk import RiskConfig
from .sizing import CadenceError


@limits.bounded
def compare_strategies(
    df: pd.DataFrame,
    items: List[Dict[str, Any]],
    *,
    initial_capital: float = 100000,
    commission: float = 0.001,
    cadence_meta: Optional[Dict[str, Any]] = None,
    request_timeframe: Optional[str] = None,
) -> Dict[str, Any]:
    """
    items: list of {name?, spec?} or {builtin_id?} 
    """
    limits.check_work(len(df), len(items))
    rows = []
    for i, item in enumerate(items):
        limits.remaining()
        label = item.get("name") or item.get("builtin_id") or f"Strategy {i+1}"
        try:
            if item.get("builtin_id"):
                spec = get_builtin(item["builtin_id"])["spec"]
                label = item.get("name") or get_builtin(item["builtin_id"])["name"]
            else:
                spec = validate_spec(item.get("spec") or {})
                label = item.get("name") or spec.get("name") or label
            risk = RiskConfig.from_spec(spec)
            risk.bind_frame_cadence(
                df,
                spec=spec,
                meta=cadence_meta,
                request_timeframe=request_timeframe,
            )
            result = run_backtest(
                df,
                DSLStrategy(spec=spec),
                initial_capital=initial_capital,
                commission=commission,
                risk=risk,
            )
            metrics = calculate_metrics(result)
            rows.append({
                "name": label,
                "success": True,
                "metrics": {
                    "total_return_pct": float(result.total_return_pct),
                    "sharpe_ratio": float(metrics.sharpe_ratio or 0),
                    "max_drawdown_pct": float(metrics.max_drawdown_pct or 0),
                    "win_rate": float(metrics.win_rate or 0),
                    "total_trades": int(metrics.total_trades),
                    "final_value": float(result.final_value),
                    "profit_factor": float(getattr(metrics, "profit_factor", 0) or 0),
                },
                "equity_curve": [
                    {"date": str(r["date"]), "equity": float(r["equity"])}
                    for r in result.equity_curve[["date", "equity"]].to_dict("records")
                ][-300:],
            })
        except CadenceError:
            raise
        except Exception as e:
            rows.append({"name": label, "success": False, "error": str(e)})

    ranked = sorted(
        [r for r in rows if r.get("success")],
        key=lambda r: r["metrics"]["sharpe_ratio"],
        reverse=True,
    )
    return {
        "count": len(rows),
        "ranked_by_sharpe": [r["name"] for r in ranked],
        "results": rows,
    }
