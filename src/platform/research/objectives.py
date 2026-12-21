"""Matched-ledger training scores; never re-penalize net returns."""

import math

from ..analytics.tearsheet import build_tearsheet


OBJECTIVES = ("net_sr", "gross_sr", "calmar", "return_dd", "cost_penalized_sr",
              "sharpe_ratio", "total_return_pct", "win_rate", "max_drawdown_pct", "final_value")


def score(result, objective, penalty=1.):
    if objective not in OBJECTIVES or not math.isfinite(penalty) or penalty < 0:
        raise ValueError("Invalid research objective or cost penalty")
    report = build_tearsheet(result)
    risk = report["risk"]
    gross_sr = report["gross_risk"]["sharpe"]
    drag = report["symbols"]["strategy"]["annual_sr_drag"]
    dd = abs(risk["max_drawdown_pct"])
    n = len(result.trades)
    metrics = {
        "total_return_pct": result.total_return_pct,
        "final_value": result.final_value,
        "max_drawdown_pct": risk["max_drawdown_pct"],
        "total_trades": n,
        "win_rate": 100 * sum(t.pnl > 0 for t in result.trades) / n if n else 0.,
        "sharpe_ratio": risk["sharpe"], "net_sr": risk["sharpe"], "gross_sr": gross_sr,
        "calmar": 100 * risk["cagr"] / dd if dd and risk["cagr"] is not None else None,
        "return_dd": result.total_return_pct / dd if dd else None,
        "annual_sr_drag": drag,
        "cost_penalized_sr": (gross_sr - penalty * drag
                              if gross_sr is not None and drag is not None else None),
    }
    return metrics, metrics[objective]
