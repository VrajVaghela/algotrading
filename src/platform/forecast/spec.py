"""Validation for directional daily forecast specs."""

import math
import re
import pandas as pd

from ..data.panel import validate_symbols
from ..sizing import normalize_timeframe
from ..strategies.seasonal import SEASONAL
from ..strategies.spreads import validate_params
from .combine import combination_settings
from .rules import _rate
from .scaling import rule_config


BASKETS = {"xs_linear_mr", "xs_momentum", *SEASONAL}


def basket_rule(spec):
    rules = spec["forecast"]["rules"]
    if rules[0]["type"] in BASKETS:
        return rules[0]
    return None


def spread_rule(spec):
    rule = spec["forecast"]["rules"][0]
    return rule if rule["type"] == "pair_spread" else None


def gap_rule(spec):
    rules = spec.get("forecast", {}).get("rules", [])
    return next((r for r in rules if r.get("type") in ("buy_on_gap", "opening_momentum")), None)


def _validate_gap(spec, rule):
    execution = spec["execution"]
    constraints = spec["constraints"]
    if spec["universe"].get("timeframe") not in ("15m", "30m", "60m"):
        raise ValueError("Opening signals need timestamped 15m, 30m or 60m bars")
    if (spec["forecast"] != {"rules":[rule]} or rule.keys() != {"type"}
            or spec["entry"] or spec["exit"] or spec["indicators"]):
        raise ValueError("Use one standalone intraday rule")
    if rule["type"] == "buy_on_gap" and constraints.get("allow_short"):
        raise ValueError("Buy on gap is long only")
    sizing = spec["sizing"]
    value = sizing.get("value")
    if (sizing.get("mode") != "percent_equity" or type(value) not in (int,float)
            or not 0 < value <= 100 or sizing.keys() - {"mode","value","half_spread"}):
        raise ValueError("Supply a positive intraday percent_equity budget up to 100%")
    required = {"product":"MIS", "fill":"next_close", "cost_preset":"india_mis",
                "execution_session":"intraday_open_close", "capital_mode":"compounding"}
    execution.setdefault("capital_mode", "compounding")
    if (any(execution.get(k) != v for k,v in required.items())
            or execution.keys() - required.keys() - {"deadline","open_impact","close_impact"}
            or spec.get("product","MIS") != "MIS"):
        raise ValueError("Intraday rules require simulated MIS, next_close and intraday_open_close")
    deadline = execution.get("deadline")
    if not isinstance(deadline,str) or not re.fullmatch(r"(1[3-4]:[0-5]\d|15:0\d|15:10)",deadline):
        raise ValueError("Configure a pre-square-off deadline from 13:00 through 15:10 IST")
    for k in ("open_impact","close_impact"):
        impact = execution.get(k)
        if type(impact) not in (int,float) or not 0 <= impact < 1:
            raise ValueError("Provide both opening and closing impact as fractions in [0,1)")


def validate_forecast(spec):
    universe = spec["universe"]
    names = validate_symbols(universe.get("symbols")) if isinstance(universe, dict) else []
    if not names:
        raise ValueError("Forecast replay requires an instrument universe")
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
    if gap := gap_rule(spec):
        return _validate_gap(spec, gap)
    if normalize_timeframe(universe.get("timeframe", "1d")) != "1d":
        raise ValueError("Forecast replay requires daily bars")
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
        if rule.get("type") in BASKETS:
            if len(config["rules"]) != 1 or rule.keys() - {"type", "params", "id"}:
                raise ValueError("Basket dollar weights cannot be mixed or rescaled")
            short = spec["constraints"].get("allow_short")
            if len(names) < 2 or (rule["type"] != "xs_momentum" and not short):
                raise ValueError("Neutral baskets require two or more symbols and simulated borrow")
            if spec["entry"] or spec["exit"] or config.get("fdm","auto") not in ("auto",1):
                raise ValueError("Individual filters and forecast multipliers would break neutrality")
            params = rule.get("params", {})
            allowed = {"gross"}
            if rule["type"] == "xs_momentum":
                allowed.update(("count", "skip"))
            if rule["type"] in SEASONAL:
                allowed.add("count")
                if spec["execution"]["fill"] != "next_open":
                    raise ValueError("Seasonal baskets require next_open")
            if not isinstance(params, dict) or params.keys() - allowed:
                raise ValueError("Unknown basket parameter")
            if "count" in allowed:
                count, skip = params.get("count", 1), params.get("skip", 0)
                if type(count) is not int or not 1 <= count <= len(names) // (2 if short else 1):
                    raise ValueError("Choose a positive count per side without overlapping ranks")
                if type(skip) is not int or skip not in (0, 21):
                    raise ValueError("Skip either zero or 21 sessions")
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
