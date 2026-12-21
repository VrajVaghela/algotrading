"""Canonical paper/research portfolio inputs; no mutable book or broker fields."""

import math
from dataclasses import dataclass
from datetime import date, timedelta

from ..data.panel import validate_symbols
from ..dsl import validate_spec
from ..forecast.combine import _weights
from ..forecast.spec import basket_rule, gap_rule, spread_rule
from ..risk import RiskConfig, merge_risk_into_spec
from ..sizing import MAX_IDM


def _date(text):
    if not isinstance(text, str) or date.fromisoformat(text).isoformat() != text:
        raise ValueError("Use YYYY-MM-DD calendar dates")
    return text


@dataclass(frozen=True)
class PortfolioSpec:
    spec: dict
    instruments: dict
    initial_capital: float
    commission: float
    slippage: float
    half_spread: float
    method: str
    weights: dict | None
    idm: float | str
    seed: int
    preset: str
    holidays: list
    expected_sr: float

    @classmethod
    def parse(
        cls,
        spec,
        portfolio=None,
        *,
        symbols=None,
        initial_capital=100000,
        commission=0.001,
        slippage=0.0005,
        half_spread=None,
        risk=None,
        **_,
    ):
        options = {} if portfolio is None else portfolio
        if not isinstance(options, dict) or options.keys() - {
            "instruments",
            "method",
            "weights",
            "idm",
            "seed",
            "preset",
            "holidays",
            "expected_sr",
        }:
            raise ValueError("Unknown portfolio settings")
        system = validate_spec(spec)
        if "protection" in system:
            raise ValueError("Use a separately funded single-strategy account for protection")
        if "forecast" not in system:
            raise ValueError("Portfolios require a directional v2 forecast")
        if risk:
            system = validate_spec(merge_risk_into_spec(system, risk))
        names = validate_symbols(symbols if symbols is not None else system["universe"]["symbols"])
        if not spread_rule(system):
            names.sort()
        elif names != system["universe"]["symbols"]:
            raise ValueError("Set ordered spread legs in the strategy before simulation")
        system["universe"]["symbols"] = names
        members = options.get("instruments", [{"symbol": s} for s in names])
        if not isinstance(members, list) or len(members) != len(names):
            raise ValueError("Supply one instrument record per symbol")
        instruments = {}
        for member in members:
            if (
                not isinstance(member, dict)
                or member.keys() - {"symbol", "group", "start", "end"}
                or member.get("symbol") not in names
                or member["symbol"] in instruments
                or not isinstance(member.get("group", ""), str)
            ):
                raise ValueError("Invalid or duplicate instrument/group")
            start, end = member.get("start"), member.get("end")
            if start is not None:
                _date(start)
            if end is not None and _date(end) <= (start or ""):
                raise ValueError("Membership end is exclusive and must follow start")
            instruments[member["symbol"]] = member
        holidays = options.get("holidays", [])
        if not isinstance(holidays, list) or len(holidays) > 5000:
            raise ValueError("Supply a bounded list of known exchange holidays")
        holidays = sorted({_date(d) for d in holidays})
        preset = options.get("preset", "dynamic")
        if preset not in ("asset_allocator", "dynamic", "semi_auto"):
            raise ValueError("Unknown portfolio preset")
        gap = gap_rule(system)
        if gap and preset != "dynamic":
            raise ValueError("Intraday simulation requires the dynamic preset")
        if preset == "asset_allocator":
            if (
                system["constraints"].get("allow_short")
                or system["sizing"].get("max_leverage", 1) > 1
                or any(system.get(k) for k in ("entry", "exit"))
            ):
                raise ValueError("Asset allocator requires long-only, unleveraged, unfiltered execution")
            system["forecast"] = {"rules": [{"type": "no_rule_long"}], "vol_span": 144, "fdm": 1}
        method = options.get("method", "equal")
        weights = options.get("weights")
        if method == "explicit":
            if not isinstance(weights, dict) or set(weights) != set(names):
                raise ValueError("Supply one explicit weight for each symbol")
            _weights([weights[k] for k in names], len(names))
        elif method not in ("equal", "handcrafted", "bootstrap") or weights is not None:
            raise ValueError("Select equal, handcrafted, bootstrap or explicit weights")
        idm = options.get("idm", "auto")
        if basket_rule(system) or spread_rule(system) or gap:
            if method != "equal" or idm not in ("auto", 1) or preset != "dynamic":
                raise ValueError("A grouped strategy supplies its own weights and budget")
            idm = 1.0
        seed = options.get("seed", 0)
        if idm != "auto" and (type(idm) not in (int, float) or not 1 <= idm <= MAX_IDM):
            raise ValueError("Expected auto IDM or a multiplier in [1,2.5]")
        if type(seed) is not int or seed < 0:
            raise ValueError("Expected nonnegative integer seed")
        if half_spread is None:
            half_spread = RiskConfig.from_spec(system).half_spread
        if gap:
            slippage = max(system["execution"][k] for k in ("open_impact", "close_impact"))
        expected = options.get("expected_sr", 0.4)
        if (
            not all(
                type(x) in (int, float) and math.isfinite(x)
                for x in (initial_capital, commission, slippage, half_spread, expected)
            )
            or initial_capital <= 0
            or not 0 <= commission < 1
            or not 0 <= slippage < 1 - half_spread
            or half_spread < 0
            or expected <= 0
        ):
            raise ValueError("Invalid portfolio capital, expected Sharpe or fees")
        system["sizing"]["half_spread"] = half_spread
        return cls(
            validate_spec(system),
            instruments,
            initial_capital,
            commission,
            slippage,
            half_spread,
            method,
            weights,
            idm,
            seed,
            preset,
            holidays,
            expected,
        )

    def active(self, symbol, day):
        record = self.instruments[symbol]
        return (record.get("start") or "") <= day < (record.get("end") or "9999-12-31")

    def review(self, day):
        if day.weekday() > 4 or day.isoformat() in self.holidays:
            return False
        if self.preset != "asset_allocator":
            return True
        # Never inspect future bars or assume the last observed bar is a week-end.
        return all(
            (day + timedelta(days=i)).isoformat() in self.holidays for i in range(1, 5 - day.weekday())
        )
