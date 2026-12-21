"""Carver ch. 11–12 feasibility guidelines, not live permissions."""

import math

from ..analytics.costs_india import cost_sr_units, round_trip_cost


def feasibility(
    *,
    icv,
    weight,
    idm,
    target,
    cost_sr,
    capital,
    preset="dynamic",
    expected_sr=0.4,
    rounded=None,
    affordable=True,
):
    if (
        preset not in ("dynamic", "asset_allocator", "semi_auto")
        or not all(
            math.isfinite(x) and x >= 0 for x in (icv, weight, idm, target, cost_sr, capital, expected_sr)
        )
        or not (icv and target and idm and expected_sr)
    ):
        raise ValueError("Invalid risk, volatility or cost inputs")
    budget = expected_sr / 3 if preset == "dynamic" else 0.08
    fmax = 10 if preset == "asset_allocator" else 20
    minimum = 4 * 16 * icv / (target * weight * idm * (fmax / 10)) if weight else None
    warnings = []
    if not weight:
        warnings.append("Zero instrument weight")
    elif capital < minimum:
        warnings.append("Below minimum capital guideline")
    if rounded == 0:
        warnings.append("Rounds to zero shares")
    if not affordable:
        warnings.append("Constrained after costs and rounding")
    if preset == "semi_auto" and cost_sr > 0.01:
        warnings.append("Semi-auto X=4 exceeds .01 SR per round trip")
    return {
        "minimum_capital": minimum,
        "cost_sr": cost_sr,
        "annual_budget": budget,
        "max_round_trips": budget / cost_sr if cost_sr else None,
        "warnings": warnings,
    }


def check_target(detail, config):
    if not detail.get("icv"):
        return {"warnings": ["No current daily risk estimate"]}
    price, icv = detail["price"], detail["icv"]
    preset = config.spec["execution"].get("cost_preset")
    if preset:
        sr = round_trip_cost(
            price,
            price,
            1,
            preset,
            slippage=config.slippage,
            half_spread=config.half_spread,
            daily_icv=icv,
            expected_order_blocks=max(1, abs(detail["target"])),
        )["cost_sr_units"]
    else:
        sr = cost_sr_units(2 * price * (config.commission + config.slippage + config.half_spread), icv)
    return feasibility(
        icv=icv,
        weight=detail["weight"],
        idm=detail["idm"],
        target=detail["annual_target"],
        cost_sr=sr,
        capital=max(0, detail["capital"]),
        preset=config.preset,
        expected_sr=config.expected_sr,
        rounded=detail["target"] if detail.get("desired") else None,
        affordable=detail["target"] == detail["requested"],
    )
