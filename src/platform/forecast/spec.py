"""Validation for directional, single-name daily forecast specs."""

import math
import pandas as pd

from ..data.panel import validate_symbols
from ..sizing import normalize_timeframe
from .combine import combination_settings
from .rules import _rate
from .scaling import rule_config


def validate_forecast(spec):
    universe = spec["universe"]
    names = validate_symbols(universe.get("symbols")) if isinstance(universe, dict) else []
    if len(names) != 1:
        raise ValueError("Forecast replay requires exactly one symbol")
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
        model, params, _ = rule_config(rule, config.get("vol_span", 36))
        if model.type == "breakout":
            model.period(params)
        elif model.type == "dsl_condition":
            model.condition(params)
        elif model.type == "carry_equity":
            for key in ("dividend_yield", "funding"):
                rate = params.get(key)
                if isinstance(rate, dict):
                    rate = rate.get(universe["symbols"][0])
                _rate(rate, pd.DatetimeIndex([], tz="Asia/Kolkata"))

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
