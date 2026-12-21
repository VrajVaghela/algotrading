"""Immutable, owner-scoped replay inputs, independent of mutable vendor history."""

from dataclasses import asdict

import pandas as pd

from ..analytics.costs_india import IndiaLedger
from ..data.panel import align_panel
from ..marketdata.base import IST
from ..web import json_safe
from .spec import PortfolioSpec


def schedule(config):
    preset = config.spec["execution"].get("cost_preset")
    return IndiaLedger(preset).schedule if preset else None


def freeze(panel, config):
    columns = ["date", "open", "high", "low", "close", "volume", "flags", "tradable"]
    return json_safe(
        {
            "version": 1,
            "config": asdict(config),
            "schedule": schedule(config),
            "market_data": panel.meta,
            "observations": {s: panel.frame(s)[columns].to_dict("records") for s in panel.symbols},
        }
    )


def restore(snapshot):
    config = PortfolioSpec(**snapshot["config"])
    if snapshot["version"] != 1 or snapshot["schedule"] != schedule(config):
        raise ValueError("Replay format or fee scenario changed; read the archived result instead")
    observed = {}
    index = pd.DatetimeIndex([], tz=IST)
    for s in sorted(config.instruments):
        frame = pd.DataFrame(snapshot["observations"][s])
        frame["date"] = pd.to_datetime(frame.date, utc=True).dt.tz_convert(IST)
        for k in ("open", "high", "low", "close", "volume"):
            frame[k] = frame[k].astype(float)
        observed[s] = frame
        index = index.union(pd.DatetimeIndex(frame.date))
    return align_panel(list(observed), index.sort_values(), observed, snapshot["market_data"]), config
