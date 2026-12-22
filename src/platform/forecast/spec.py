"""Validation for directional daily forecast specs."""

import math
import pandas as pd

from ..data.panel import validate_symbols
from ..sizing import normalize_timeframe
from ..strategies.spreads import validate_params
from .combine import combination_settings
from .rules import _rate
from .scaling import rule_config


def basket_rule(spec):
    rules = spec["forecast"]["rules"]
    if rules[0]["type"] == "xs_linear_mr":
        return rules[0]
    return None


def spread_rule(spec):
    rule = spec["forecast"]["rules"][0]
    return rule if rule["type"] == "pair_spread" else None


def validate_forecast(spec):
    universe = spec["universe"]
    names = validate_symbols(universe.get("symbols")) if isinstance(universe, dict) else []
    if not names:
        raise ValueError("Forecast replay requires an instrument universe")
    if normalize_timeframe(universe.get("timeframe", "1d")) != "1d":
        raise ValueError("Forecast replay requires daily bars")
    universe["symbols"] = names
    if {"spread", "basket", "portfolio", "units"} & spec.keys():
        raise ValueError("Unsupported mixed forecast kind or units")
    if any(set(spec[k]) - {"long","short"} for k in ("entry","exit")):
        raise ValueError("Unknown directional filter")
    if any(v is not None and not math.isfinite(v) for k,v in spec["constraints"].items()
           if k in ("half_spread","max_drawdown_pct","stop_loss_pct","take_profit_pct")):
        raise ValueError("Expected finite forecast limits")
    config = spec["forecast"]
    combination_settings(config)
    for rule in config["rules"]:
        if rule.get("type") == "pair_spread":
            if (len(config["rules"]) != 1 or rule.keys() - {"type", "params", "id"}
                    or config.get("fdm","auto") not in ("auto",1)
                    or config.get("weights_method","equal") != "equal" or "vol_span" in config):
                raise ValueError("Spread units cannot be mixed or rescaled")
            if spec["entry"] or spec["exit"] or not spec["constraints"].get("allow_short"):
                raise ValueError("Spreads require simulated borrow and no individual filters")
            validate_params(rule.get("params", {}), len(names))
            continue
        if rule.get("type") == "xs_linear_mr":
            if len(config["rules"]) != 1 or rule.keys() - {"type", "params", "id"}:
                raise ValueError("Basket dollar weights cannot be mixed or rescaled")
            if len(names) < 2 or not spec["constraints"].get("allow_short"):
                raise ValueError("Neutral baskets require two or more symbols and simulated borrow")
            if spec["entry"] or spec["exit"] or config.get("fdm","auto") not in ("auto",1):
                raise ValueError("Individual filters and forecast multipliers would break neutrality")
            params = rule.get("params", {})
            if not isinstance(params, dict) or params.keys() - {"gross"}:
                raise ValueError("Only gross is configurable for cross-sectional reversion")
            gross = params.get("gross",.8)
            if type(gross) not in (int,float) or not 0 < gross <= 1:
                raise ValueError("Use a gross fraction in (0,1]")
            if spec["execution"].setdefault("inertia",0) != 0:
                raise ValueError("Basket targets cannot use per-leg inertia")
            continue
        model, params, _ = rule_config(rule, config.get("vol_span", 36))
        if model.type == "breakout":
            model.period(params)
        elif model.type == "dsl_condition":
            model.condition(params)
        elif model.type == "carry_equity":
            for key in ("dividend_yield", "funding"):
                rate = params.get(key)
                for name in names:
                    _rate(rate.get(name) if isinstance(rate, dict) else rate,
                          pd.DatetimeIndex([], tz="Asia/Kolkata"))

    sizing = spec["sizing"]
    if sizing.get("mode") != "volatility_target" or sizing.keys() - {
        "mode", "value", "target_annual_vol", "max_leverage", "half_spread"
    }:
        raise ValueError("Use volatility_target sizing without ATR overrides")
    for key in ("value", "target_annual_vol"):
        v = sizing.get(key, 20)
        if type(v) not in (int, float) or not 0 < v <= 100:
            raise ValueError("Use a positive annual volatility fraction or percentage up to 100")
    if not math.isfinite(sizing.get("max_leverage", 1.)):
        raise ValueError("Expected finite leverage")
    execution = spec["execution"]
    if execution.keys() - {"fill","product","rounding","inertia","capital_mode","cost_preset"}:
        raise ValueError("Unknown forecast execution setting")
    if execution.setdefault("capital_mode", "compounding") not in ("compounding", "loss_only", "fixed"):
        raise ValueError("Unknown capital mode")
    if execution.setdefault("rounding", "whole_shares") != "whole_shares":
        raise ValueError("Forecast targets use whole shares")
    inertia = execution.setdefault("inertia", .10)
    if type(inertia) not in (int, float) or not 0 <= inertia < 1:
        raise ValueError("Inertia must be a fraction in [0,1)")
    short = spec["constraints"].get("allow_short")
    product = "SIMULATED_BORROW" if short else "CNC"
    if execution.setdefault("product", product) != product or spec.get("product", product) != product:
        raise ValueError(f"Expected forecast product {product}")
    if execution.get("cost_preset") not in (None, "india_mis" if short else "india_cnc"):
        raise ValueError("Incompatible forecast fee scenario")
