"""Execute Strategy Specs via the existing BaseStrategy interface."""

from __future__ import annotations

import ast
import operator
import re
from typing import Any, Dict

import numpy as np
import pandas as pd

from ..indicators import TechnicalIndicators
from ..strategy import BaseStrategy, Signal
from .dsl import validate_spec


_OPS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Mod: operator.mod,
}


def _normalize_bool_expr(expr: str) -> str:
    text = str(expr).strip()
    text = re.sub(r"\bAND\b", "and", text, flags=re.IGNORECASE)
    text = re.sub(r"\bOR\b", "or", text, flags=re.IGNORECASE)
    text = re.sub(r"\bNOT\b", "not", text, flags=re.IGNORECASE)
    return text


def eval_expression(expr: str, frame: Dict[str, pd.Series], index: pd.Index) -> pd.Series:
    tree = ast.parse(_normalize_bool_expr(expr), mode="eval")

    def _eval(node):
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.BoolOp):
            values = [_eval(v) for v in node.values]
            out = values[0]
            for v in values[1:]:
                out = (out & v) if isinstance(node.op, ast.And) else (out | v)
            return out
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return ~_eval(node.operand)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -_eval(node.operand)
        if isinstance(node, ast.BinOp):
            return _OPS[type(node.op)](_eval(node.left), _eval(node.right))
        if isinstance(node, ast.Compare):
            left = _eval(node.left)
            result = None
            for op, comparator in zip(node.ops, node.comparators):
                right = _eval(comparator)
                part = _OPS[type(op)](left, right)
                result = part if result is None else (result & part)
                left = right
            return result
        if isinstance(node, ast.Name):
            if node.id in ("true", "True"):
                return pd.Series(True, index=index)
            if node.id in ("false", "False"):
                return pd.Series(False, index=index)
            if node.id not in frame:
                raise KeyError(f"Unknown name in expression: {node.id}")
            return frame[node.id]
        if isinstance(node, ast.Constant):
            return pd.Series(node.value, index=index)
        raise ValueError(f"Unsupported expression node: {type(node).__name__}")

    result = _eval(tree)
    if isinstance(result, pd.Series):
        return result.fillna(False).astype(bool)
    return pd.Series(bool(result), index=index)


def _eval_scalar(expr: str, env: Dict[str, Any]) -> bool:
    if not expr:
        return False
    tree = ast.parse(_normalize_bool_expr(expr), mode="eval")

    def _eval(node):
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.BoolOp):
            vals = [_eval(v) for v in node.values]
            return all(vals) if isinstance(node.op, ast.And) else any(vals)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not _eval(node.operand)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -_eval(node.operand)
        if isinstance(node, ast.BinOp):
            return _OPS[type(node.op)](_eval(node.left), _eval(node.right))
        if isinstance(node, ast.Compare):
            left = _eval(node.left)
            for op, comparator in zip(node.ops, node.comparators):
                right = _eval(comparator)
                if not _OPS[type(op)](left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.Name):
            if node.id in ("true", "True"):
                return True
            if node.id in ("false", "False"):
                return False
            return env[node.id]
        if isinstance(node, ast.Constant):
            return node.value
        raise ValueError(f"Unsupported node {type(node)}")

    return bool(_eval(tree))


def _compute_indicators(df: pd.DataFrame, spec: Dict[str, Any]) -> pd.DataFrame:
    ti = TechnicalIndicators
    out = df.copy()
    inputs = [name for name in ("open", "high", "low", "close", "volume") if name in out]
    if "tradable" in df:
        out[inputs] = out[inputs].where(df["tradable"].fillna(False), axis=0)
    for ind in spec.get("indicators") or []:
        iid = ind["id"]
        itype = ind["type"]
        params = ind.get("params") or {}
        period = int(params.get("period", 14))
        source = params.get("source", "close")
        series = out[source] if source in out.columns else out["close"]

        if itype == "sma":
            out[iid] = ti.sma(series, period)
        elif itype == "ema":
            out[iid] = ti.ema(series, period)
        elif itype == "rsi":
            out[iid] = ti.rsi(series, period)
        elif itype == "vwap":
            if "volume" in out.columns:
                out[iid] = ti.vwap(out["high"], out["low"], out["close"], out["volume"])
            else:
                out[iid] = ti.sma(out["close"], period)
        elif itype == "atr":
            out[iid] = ti.atr(out["high"], out["low"], out["close"], period)
        elif itype == "adx":
            out[iid] = ti.adx(out["high"], out["low"], out["close"], period)
        elif itype == "obv":
            vol = out["volume"] if "volume" in out.columns else pd.Series(0, index=out.index)
            out[iid] = ti.obv(out["close"], vol)
        elif itype == "stoch":
            k, d = ti.stochastic(out["high"], out["low"], out["close"], period)
            out[iid] = k
            out[f"{iid}_d"] = d
        elif itype == "macd":
            fast = int(params.get("fast", 12))
            slow = int(params.get("slow", 26))
            signal_p = int(params.get("signal", 9))
            macd_line, sig_line, hist = ti.macd(series, fast, slow, signal_p)
            component = params.get("component", "macd")
            out[iid] = {"signal": sig_line, "hist": hist}.get(component, macd_line)
        elif itype == "bollinger":
            upper, mid, lower = ti.bollinger_bands(
                series, period, float(params.get("std_dev", 2.0))
            )
            band = params.get("band", "middle")
            out[iid] = {"upper": upper, "lower": lower}.get(band, mid)
        else:
            raise ValueError(f"Unsupported indicator type: {itype}")
    # Keep the observed prices for marks and audit, not as indicator inputs.
    if "tradable" in df:
        out[inputs] = df[inputs]
    return out


class DSLStrategy(BaseStrategy):
    """Strategy driven entirely by a validated Spec."""

    def __init__(self, spec: Dict[str, Any] = None, **kwargs):
        self.spec = validate_spec(spec or {})
        super().__init__(
            name=self.spec.get("name", "DSL Strategy"),
            params={"spec": self.spec},
            data_timeframe=kwargs.get("data_timeframe")
            or (self.spec.get("universe") or {}).get("timeframe"),
        )

    def generate_signals(self, df: pd.DataFrame) -> pd.DataFrame:
        data = _compute_indicators(df, self.spec)
        base_frame: Dict[str, pd.Series] = {
            "open": data["open"],
            "high": data["high"],
            "low": data["low"],
            "close": data["close"],
            "volume": data["volume"] if "volume" in data.columns else pd.Series(0, index=data.index),
            "stop_pct": pd.Series(0.0, index=data.index),
            "take_pct": pd.Series(0.0, index=data.index),
        }
        for ind in self.spec.get("indicators") or []:
            iid = ind["id"]
            if iid in data.columns:
                base_frame[iid] = data[iid]

        entry = self.spec.get("entry") or {}
        exit_ = self.spec.get("exit") or {}
        entry_expr = entry.get("long") or ""
        exit_expr = exit_.get("long") or ""

        # Precompute vectorized predicates for speed when stop_pct unused
        uses_stop = "stop_pct" in exit_expr or "take_pct" in exit_expr
        if not uses_stop and entry_expr:
            long_entry = eval_expression(entry_expr, base_frame, data.index)
            long_exit = (
                eval_expression(exit_expr, base_frame, data.index)
                if exit_expr
                else pd.Series(False, index=data.index)
            )
        else:
            long_entry = long_exit = None

        signals = np.full(len(data), Signal.HOLD.value, dtype=int)
        in_pos = False
        entry_price = 0.0
        closes = data["close"].to_numpy(dtype=float)
        prev_enter = False
        prev_leave = False
        eligible = df["tradable"].fillna(False).to_numpy() if "tradable" in df else None

        for i in range(len(data)):
            if eligible is not None and not eligible[i]:
                continue
            env = {k: (float(v.iloc[i]) if isinstance(v, pd.Series) else v) for k, v in base_frame.items()}
            env["close"] = float(closes[i])
            if in_pos and entry_price:
                env["stop_pct"] = max(0.0, (entry_price - closes[i]) / entry_price * 100.0)
                env["take_pct"] = max(0.0, (closes[i] - entry_price) / entry_price * 100.0)
            else:
                env["stop_pct"] = 0.0
                env["take_pct"] = 0.0

            enter_now = bool(long_entry.iloc[i]) if long_entry is not None else _eval_scalar(entry_expr, env)
            leave_now = bool(long_exit.iloc[i]) if long_exit is not None else _eval_scalar(exit_expr, env)
            # Edge triggers: fire on False→True transitions
            enter_edge = enter_now and not prev_enter
            leave_edge = leave_now and not prev_leave
            # Stops should fire on level (any bar while true)
            if uses_stop and in_pos and leave_now:
                leave_edge = True

            if not in_pos and enter_edge:
                signals[i] = Signal.BUY.value
                in_pos = True
                entry_price = float(closes[i])
            elif in_pos and leave_edge:
                signals[i] = Signal.SELL.value
                in_pos = False
                entry_price = 0.0

            prev_enter = enter_now
            prev_leave = leave_now

        data["signal"] = signals
        return data
