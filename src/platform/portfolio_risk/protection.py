"""Single-strategy protection overlays for directional daily forecasts."""

import math

from .cppi import allocation
from .kelly import nonnegative
from .regime import IndiaVix
from .stops import trail


class Protection:
    def __init__(self, config, checkpoint=None):
        if not isinstance(config, dict) or not config or config.keys() - {"cppi", "vix", "trail"}:
            raise ValueError("Choose cppi, vix or trail protection")
        for value in config.values():
            if not isinstance(value, dict):
                raise TypeError("Expected protection settings objects")
        self.cppi = config.get("cppi")
        if self.cppi is not None:
            if self.cppi.keys() - {"drawdown", "multiplier"}:
                raise ValueError("Set leverage only in strategy sizing")
            allocation(1.0, 1.0, **self.cppi)
        self.vix = IndiaVix(**config["vix"]) if "vix" in config else None
        self.x = None
        if "trail" in config:
            self.x = nonnegative(config["trail"].get("x", 4.0), "stop distance")
            if not self.x or config["trail"].keys() - {"x"}:
                raise ValueError("Choose a positive volatility multiple x")
        self.state = checkpoint or {}

    def budget(self, equity, peak, leverage):
        return allocation(equity, peak, leverage=leverage, **self.cppi)

    def constrain(self, detail, row, peak, equity):
        pos, target = detail["position"], detail["target"]
        price = detail["price"]
        state = {}
        reason = None
        if self.x and pos:
            entry = self.state.get("entry")
            close_entry = entry and entry["close_date"] == str(row["date"])
            previous = None if entry else self.state.get("stop")
            if not entry and not previous:
                raise ValueError("Missing trailing stop checkpoint")
            sigma = float(detail["sigma"]) * price
            if entry and (not math.isfinite(sigma) or sigma <= 0):
                sigma = entry["sigma"]
            state["stop"] = trail(
                previous,
                1 if pos > 0 else -1,
                price if close_entry else float(row["high"]),
                price if close_entry else float(row["low"]),
                price,
                sigma,
                self.x,
            )
            if state["stop"]["hit"]:
                target, reason = 0, "vol_stop"
        if self.cppi is not None:
            budget = self.budget(equity, peak, detail["max_leverage"])
            state["cppi"] = budget
            cap = math.floor(budget["exposure"] / price)
            if not reason and (abs(target) > cap or abs(pos) > cap):
                target, reason = max(-cap, min(cap, target)), "cppi"
        if self.vix:
            state["vix"] = self.vix.as_of(row["date"])
            status = state["vix"]["status"]
            if reason != "vol_stop":
                if status == "flat":
                    target, reason = 0, "vix_flat"
                elif status == "half":
                    target, reason = int(target / 2), "vix_half"
                elif status in ("stale", "missing") and (abs(target) > abs(pos) or target * pos < 0):
                    target, reason = (0 if target * pos < 0 else pos), "vix_" + status
        if reason:
            detail.update(target=target, delta=target - pos, reason=reason)
        self.state = state
        detail["protection"] = state

    def permits(self, date, intent, opening):
        """A newly restrictive publication can veto but never create an increase."""
        if not self.vix:
            return True
        status = self.vix.as_of(date, opening)["status"]
        return status == "normal" or (status == "half" and intent["vix_status"] == "half")
