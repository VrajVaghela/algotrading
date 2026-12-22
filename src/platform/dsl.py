"""Strategy DSL schema, validation, and helpers."""

from __future__ import annotations

import ast
import re
from copy import deepcopy
from typing import Any, Dict, List

from .analytics.costs_india import PRESETS

ALLOWED_INDICATORS = {
    "sma",
    "ema",
    "rsi",
    "macd",
    "bollinger",
    "vwap",
    "atr",
    "adx",
    "stoch",
    "obv",
}

PRICE_FIELDS = {"open", "high", "low", "close", "volume"}
SPECIAL_FIELDS = {"stop_pct", "take_pct"}
LEGACY_WARNING = "Legacy same_close replay is biased and cannot be used as readiness evidence."


def fill_timing(spec):
    return (spec.get("execution") or {}).get("fill", "next_open" if spec.get("version") == 2 else "same_close")


class DSLValidationError(ValueError):
    def __init__(self, errors: List[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


def default_spec(**overrides: Any) -> Dict[str, Any]:
    """Original v1 schema builder. New Studio, compiler and library drafts opt into next_open."""
    spec = {
        "version": 1,
        "name": "Untitled strategy",
        "universe": {"symbols": ["BANKNIFTY"], "timeframe": "1d", "market": "IN"},
        "indicators": [
            {"id": "rsi", "type": "rsi", "params": {"period": 14}},
        ],
        "entry": {"long": "rsi < 30"},
        "exit": {"long": "rsi > 70"},
        "sizing": {"mode": "percent_equity", "value": 95},
        "constraints": {"allow_short": False, "session": "NSE"},
    }
    spec.update(overrides)
    return spec


def _validate_expression(expr: str, known_ids: set) -> List[str]:
    errors: List[str] = []
    if not expr or not str(expr).strip():
        return ["Expression is empty"]

    text = str(expr).strip()
    py = re.sub(r"\bAND\b", "and", text, flags=re.IGNORECASE)
    py = re.sub(r"\bOR\b", "or", py, flags=re.IGNORECASE)
    py = re.sub(r"\bNOT\b", "not", py, flags=re.IGNORECASE)

    try:
        tree = ast.parse(py, mode="eval")
    except SyntaxError as e:
        return [f"Invalid expression syntax: {e.msg}"]

    allowed_names = known_ids | PRICE_FIELDS | SPECIAL_FIELDS | {"true", "false"}

    class Visitor(ast.NodeVisitor):
        def visit_Name(self, node: ast.Name):
            if node.id not in allowed_names:
                errors.append(f"Unknown identifier '{node.id}'")
            self.generic_visit(node)

        def visit_Call(self, node: ast.Call):
            errors.append("Function calls are not allowed in expressions")
            self.generic_visit(node)

        def visit_Attribute(self, node: ast.Attribute):
            errors.append("Attribute access is not allowed")
            self.generic_visit(node)

        def visit_Subscript(self, node: ast.Subscript):
            errors.append("Subscripts are not allowed")
            self.generic_visit(node)

    Visitor().visit(tree)
    return errors


def validate_spec(spec: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(spec, dict):
        raise DSLValidationError(["Spec must be an object"])

    errors: List[str] = []
    spec = deepcopy(spec)
    forecast = "forecast" in spec
    spec.setdefault("version", 2 if forecast else 1)
    if forecast and spec["version"] != 2:
        raise DSLValidationError(["Forecast specs require version 2"])
    spec.setdefault("name", "Untitled strategy")
    spec.setdefault("universe", {"symbols": ["BANKNIFTY"], "timeframe": "1d", "market": "IN"})
    spec.setdefault("indicators", [])
    spec.setdefault("entry", {})
    spec.setdefault("exit", {})
    spec.setdefault("sizing", {"mode":"volatility_target", "value":20} if forecast
                    else {"mode":"percent_equity", "value":95})
    spec.setdefault("constraints", {"allow_short": False, "session": "NSE"})
    if type(spec["version"]) is not int or spec["version"] not in (1, 2):
        raise DSLValidationError(["Unsupported strategy version"])
    if "execution" in spec and not isinstance(spec["execution"], dict):
        raise DSLValidationError(["execution must be an object"])
    if spec["version"] == 2:
        spec.setdefault("execution", {}).setdefault("fill", "next_open")
    allowed = ("next_open", "next_close", "same_close") if spec["version"] == 1 else ("next_open", "next_close")
    if fill_timing(spec) not in allowed:
        errors.append("Unsupported execution.fill for this version")
    preset = spec.get("execution", {}).get("cost_preset")
    if preset is not None:
        if preset not in PRESETS:
            errors.append("Unknown execution.cost_preset")
        if fill_timing(spec) == "same_close":
            errors.append("Select next_open or next_close before applying an India fee scenario")
    for field in ("constraints", "entry", "exit", "sizing"):
        if not isinstance(spec[field], dict):
            raise DSLValidationError([f"{field} must be an object"])
    if not isinstance(spec["constraints"].get("allow_short", False), bool):
        errors.append("constraints.allow_short must be a boolean")
    if spec["constraints"].get("allow_short") and spec["entry"].get("short"):
        if preset == "india_cnc":
            errors.append("CNC fees cannot be used for short positions")
        execution = spec.setdefault("execution", {})
        if any(str(product).upper() != "SIMULATED_BORROW" for product in (
            spec.get("product", "SIMULATED_BORROW"), execution.get("product", "SIMULATED_BORROW")
        )):
            errors.append("Short DSL positions require simulated borrow, not a delivery product")
        execution["product"] = "SIMULATED_BORROW"

    inds = spec["indicators"]
    if not isinstance(inds, list):
        errors.append("indicators must be a list")
        inds = []
        spec["indicators"] = inds

    ids = set()
    for i, ind in enumerate(inds):
        if not isinstance(ind, dict):
            errors.append(f"indicators[{i}] must be an object")
            continue
        itype = (ind.get("type") or "").lower()
        if itype not in ALLOWED_INDICATORS:
            errors.append(f"indicators[{i}].type '{itype}' not allowed")
        iid = ind.get("id") or itype
        if not iid:
            errors.append(f"indicators[{i}] missing id")
        elif iid in PRICE_FIELDS | SPECIAL_FIELDS | {"signal", "tradable", "date", "flags"}:
            errors.append(f"Reserved indicator id '{iid}'")
        elif iid in ids:
            errors.append(f"Duplicate indicator id '{iid}'")
        else:
            ids.add(str(iid))
            ind["id"] = str(iid)
            ind["type"] = itype
            ind.setdefault("params", {})

    known = ids | PRICE_FIELDS | SPECIAL_FIELDS
    entry = spec.get("entry") or {}
    exit_ = spec.get("exit") or {}
    for side in ("long", "short"):
        if side in entry and entry[side]:
            errors.extend([f"entry.{side}: {e}" for e in _validate_expression(entry[side], known)])
        if side in exit_ and exit_[side]:
            errors.extend([f"exit.{side}: {e}" for e in _validate_expression(exit_[side], known)])

    if not forecast and not (entry.get("long") or entry.get("short")):
        errors.append("entry requires at least a long or short expression")

    sizing = spec.get("sizing") or {}
    allowed_modes = (None, "percent_equity", "fixed_shares", "risk_percent", "volatility_target")
    if sizing.get("mode") not in allowed_modes:
        errors.append(
            "sizing.mode must be percent_equity, risk_percent, fixed_shares, or volatility_target"
        )
    for key in ("atr_period", "atr_stop_mult", "max_leverage", "target_annual_vol", "half_spread"):
        if key in sizing and sizing[key] is not None:
            try:
                num = float(sizing[key])
                if num < 0:
                    errors.append(f"sizing.{key} must be >= 0")
                elif key == "atr_period":
                    sizing["atr_period"] = max(1, int(num))
                else:
                    sizing[key] = num
            except (TypeError, ValueError):
                errors.append(f"sizing.{key} must be a number")
    spec["sizing"] = sizing

    constraints = spec.get("constraints") or {}
    for key in ("stop_loss_pct", "take_profit_pct", "max_drawdown_pct", "half_spread"):
        if key in constraints and constraints[key] is not None:
            try:
                val = float(constraints[key])
                if val < 0:
                    errors.append(f"constraints.{key} must be >= 0")
                else:
                    constraints[key] = val
            except (TypeError, ValueError):
                errors.append(f"constraints.{key} must be a number")
    spec["constraints"] = constraints

    if "risk_limits" in spec:
        from .portfolio_risk.limits import validate
        try:
            validate(spec["risk_limits"])
        except (ValueError, TypeError, OverflowError) as exc:
            errors.append(str(exc))
    if "protection" in spec:
        from .portfolio_risk.protection import Protection
        try:
            if (not forecast or len(spec["universe"]["symbols"]) != 1
                    or spec["universe"].get("timeframe", "1d") != "1d"):
                raise ValueError("Protection requires a single daily v2 forecast in simulation")
            Protection(spec["protection"])
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            errors.append(str(exc))
    if forecast and not errors:
        from .forecast.spec import validate_forecast
        from .marketdata.base import MarketDataError
        try:
            validate_forecast(spec)
        except (ValueError, TypeError, KeyError, AttributeError, MarketDataError, OverflowError) as exc:
            errors.append(str(exc))
    if errors:
        raise DSLValidationError(errors)
    return spec


def spec_to_python_stub(spec: Dict[str, Any]) -> str:
    """Export Spec as a BaseStrategy subclass stub (advanced path; not executed)."""
    raw = (spec.get("name") or "Custom").title().replace(" ", "")
    name = re.sub(r"[^A-Za-z0-9_]", "", raw) or "Custom"
    return f'''"""Auto-generated from Strategy Spec — review before use."""
from src.platform.dsl_strategy import DSLStrategy

class {name}Strategy(DSLStrategy):
    """Generated wrapper; execution uses the embedded Spec."""

    DEFAULT_SPEC = {repr(spec)}

    def __init__(self, **kwargs):
        super().__init__(spec=self.DEFAULT_SPEC, **kwargs)
'''


def humanize_spec(spec: Dict[str, Any]) -> str:
    if "forecast" in spec:
        from .strategies.seasonal import SEASONAL

        kind = spec["forecast"]["rules"][0]["type"]
        if kind in SEASONAL:
            return f"{SEASONAL[kind]}. Month-end ranks, simulated borrow and next-open fills only."
        if spec.get("execution", {}).get("execution_session") == "intraday_open_close":
            return f"Simulated MIS at later bar closes. Exit before {spec['execution']['deadline']} IST."
        if spec["forecast"]["rules"][0]["type"] == "pair_spread":
            method = spec["forecast"]["rules"][0].get("params", {}).get("method", "ols")
            return f"Daily {method} spread. Joint legs, simulated borrow, {fill_timing(spec)} only."
        if spec["forecast"]["rules"][0]["type"] == "xs_linear_mr":
            return f"Daily neutral basket. Common gross budget, simulated borrow, {fill_timing(spec)} only."
        if spec["forecast"]["rules"][0]["type"] == "xs_momentum":
            side = "simulated borrow" if spec["constraints"].get("allow_short") else "long only"
            return f"252-session momentum basket, 25 daily tranches, {side}, {fill_timing(spec)} simulation."
        rules = ", ".join(r["type"] for r in spec["forecast"]["rules"])
        return f"Daily forecasts: {rules}. Volatility targets, {fill_timing(spec)} simulation only."
    entry = (spec.get("entry") or {}).get("long") or (spec.get("entry") or {}).get("short") or "?"
    exit_ = (spec.get("exit") or {}).get("long") or (spec.get("exit") or {}).get("short") or "?"
    inds = ", ".join(i.get("id", i.get("type", "?")) for i in (spec.get("indicators") or []))
    return f"Indicators: {inds or 'none'}. Enter when: {entry}. Exit when: {exit_}."
