"""Curated unique strategy library (India-first)."""

from __future__ import annotations

from typing import Any, Dict, List

from .dsl import default_spec, validate_spec


def builtin_strategies() -> List[Dict[str, Any]]:
    catalog = [
        {
            "id": "builtin_rsi_mean_reversion",
            "name": "RSI Mean Reversion",
            "tags": ["mean-reversion", "rsi", "india"],
            "description": "Long when RSI is oversold; exit when RSI is overbought.",
            "spec": default_spec(
                name="RSI Mean Reversion",
                indicators=[{"id": "rsi", "type": "rsi", "params": {"period": 14}}],
                entry={"long": "rsi < 30"},
                exit={"long": "rsi > 70"},
            ),
        },
        {
            "id": "builtin_ema_trend",
            "name": "EMA Trend Ride",
            "tags": ["trend", "ema", "india"],
            "description": "Ride uptrends when fast EMA is above slow EMA.",
            "spec": default_spec(
                name="EMA Trend Ride",
                indicators=[
                    {"id": "fast_ma", "type": "ema", "params": {"period": 20}},
                    {"id": "slow_ma", "type": "ema", "params": {"period": 50}},
                ],
                entry={"long": "fast_ma > slow_ma"},
                exit={"long": "fast_ma < slow_ma"},
            ),
        },
        {
            "id": "builtin_vwap_reclaim",
            "name": "VWAP Reclaim",
            "tags": ["intraday", "vwap", "india"],
            "description": "Buy reclaim of VWAP; exit on loss of VWAP.",
            "spec": default_spec(
                name="VWAP Reclaim",
                universe={"symbols": ["BANKNIFTY"], "timeframe": "5m", "market": "IN"},
                indicators=[{"id": "vwap", "type": "vwap", "params": {}}],
                entry={"long": "close > vwap"},
                exit={"long": "close < vwap"},
            ),
        },
        {
            "id": "builtin_bollinger_snap",
            "name": "Bollinger Snapback",
            "tags": ["mean-reversion", "bollinger", "india"],
            "description": "Fade lower-band touches; take profit at upper band.",
            "spec": default_spec(
                name="Bollinger Snapback",
                indicators=[
                    {"id": "bb_lower", "type": "bollinger", "params": {"period": 20, "std_dev": 2.0, "band": "lower"}},
                    {"id": "bb_upper", "type": "bollinger", "params": {"period": 20, "std_dev": 2.0, "band": "upper"}},
                ],
                entry={"long": "close < bb_lower"},
                exit={"long": "close > bb_upper"},
            ),
        },
        {
            "id": "builtin_macd_momentum",
            "name": "MACD Momentum",
            "tags": ["momentum", "macd", "india"],
            "description": "Enter when MACD line crosses above signal; exit on cross below.",
            "spec": default_spec(
                name="MACD Momentum",
                indicators=[
                    {"id": "macd_line", "type": "macd", "params": {"fast": 12, "slow": 26, "signal": 9, "component": "macd"}},
                    {"id": "macd_sig", "type": "macd", "params": {"fast": 12, "slow": 26, "signal": 9, "component": "signal"}},
                ],
                entry={"long": "macd_line > macd_sig"},
                exit={"long": "macd_line < macd_sig"},
            ),
        },
        {
            "id": "builtin_rsi_vwap_combo",
            "name": "RSI + VWAP Confirmation",
            "tags": ["combo", "rsi", "vwap", "india"],
            "description": "Oversold RSI only with price above VWAP; exit on RSI exhaustion or VWAP loss.",
            "spec": default_spec(
                name="RSI + VWAP Confirmation",
                indicators=[
                    {"id": "rsi", "type": "rsi", "params": {"period": 14}},
                    {"id": "vwap", "type": "vwap", "params": {}},
                ],
                entry={"long": "rsi < 35 AND close > vwap"},
                exit={"long": "rsi > 65 OR close < vwap"},
            ),
        },
        {
            "id": "builtin_trend_rsi_filter",
            "name": "Trend with RSI Filter",
            "tags": ["trend", "rsi", "filter", "india"],
            "description": "EMA uptrend entries only when RSI is not overbought; exit on trend break or RSI > 75.",
            "spec": default_spec(
                name="Trend with RSI Filter",
                indicators=[
                    {"id": "fast_ma", "type": "ema", "params": {"period": 50}},
                    {"id": "slow_ma", "type": "ema", "params": {"period": 200}},
                    {"id": "rsi", "type": "rsi", "params": {"period": 14}},
                ],
                entry={"long": "fast_ma > slow_ma AND rsi > 40 AND rsi < 65"},
                exit={"long": "fast_ma < slow_ma OR rsi > 75"},
            ),
        },
        {
            "id": "builtin_rsi_stop",
            "name": "RSI with 2% Stop",
            "tags": ["risk", "rsi", "stop", "india"],
            "description": "RSI mean reversion protected by a 2% stop-loss.",
            "spec": default_spec(
                name="RSI with 2% Stop",
                indicators=[{"id": "rsi", "type": "rsi", "params": {"period": 14}}],
                entry={"long": "rsi < 30"},
                exit={"long": "rsi > 70 OR stop_pct >= 2"},
            ),
        },
    ]
    for suffix, name, extra in (
        ("trend", "EWMAC trend", []),
        ("breakout_combo", "EWMAC trend and breakout", [{"type":"breakout","params":{"lookback":40}}]),
    ):
        rules = [{"type":"ewmac","params":{"fast":16,"slow":64}}, *extra]
        catalog.append(dict(id="builtin_ewmac_"+suffix, name=name, tags=["forecast","trend","india"],
                            description="Daily long-only, 20% volatility target. Simulation only.",
                            spec=dict(version=2, name=name, universe={"symbols":["RELIANCE"],"timeframe":"1d"},
                                      forecast={"rules":rules, "weights_method":"equal", "fdm":"auto"})))
    for kind, name, params in (
        ("zscore_mr", "Linear mean reversion", {"lookback":20}),
        ("bollinger_mr", "Bollinger mean reversion", {"lookback":20, "entry_z":1}),
        ("xs_linear_mr", "Cross-sectional mean reversion", {"gross":.8}),
    ):
        basket = kind == "xs_linear_mr"
        symbols = ["RELIANCE", "TCS", "INFY", "HDFCBANK"] if basket else ["RELIANCE"]
        catalog.append({
            "id":"builtin_"+kind, "name":name, "tags":["forecast","mean reversion","india"],
            "description":("Daily neutral basket, 80% gross with simulated borrow." if basket
                           else "Daily, long-only. Compare closes with 20 prior sessions."),
            "spec":{"version":2, "name":name, "universe":{"symbols":symbols, "timeframe":"1d"},
                    "constraints":{"allow_short":basket},
                    "forecast":{"rules":[{"type":kind,"params":params}]}},
        })
    catalog.append({
        "id":"builtin_pair_kalman", "name":"Kalman pair · INFY / TCS",
        "tags":["forecast","pairs","india"],
        "description":"Trade the pre-update innovation using a normalized hedge. Simulated borrow only.",
        "spec":{"version":2, "name":"Kalman pair · INFY / TCS",
                "universe":{"symbols":["INFY","TCS"],"timeframe":"1d"},
                "constraints":{"allow_short":True},
                "forecast":{"rules":[{"type":"pair_spread","params":{"method":"kalman","window":60}}]}},
    })
    for kind,name in (("buy_on_gap","Buy on gap"),("opening_momentum","Opening gap momentum")):
        catalog.append({
            "id":"builtin_"+kind, "name":name, "tags":["forecast","intraday","india"],
            "description":"60m simulated MIS. Observe the open; use a later bar close. No scheduled or live orders.",
            "spec":{"version":2, "name":name, "universe":{"symbols":["INFY","TCS"],"timeframe":"60m"},
                    "constraints":{"allow_short":False},
                    "forecast":{"rules":[{"type":kind}]},
                    "sizing":{"mode":"percent_equity","value":80},
                    "execution":{"execution_session":"intraday_open_close","product":"MIS",
                                 "fill":"next_close","open_impact":.001,"close_impact":.0005,
                                 "deadline":"15:10","cost_preset":"india_mis"}},
        })
    for kind, name, params, symbols in (
        ("ts_momentum", "Time-series momentum", {"lookback":250,"hold":25}, ["RELIANCE"]),
        ("xs_momentum", "Cross-sectional momentum", {"count":1,"skip":21,"gross":.8},
         ["RELIANCE","TCS","INFY","HDFCBANK"]),
    ):
        catalog.append({
            "id":"builtin_"+kind, "name":name, "tags":["forecast","momentum","india"],
            "description":("Long only, 25 daily tranches. Rank 252-session returns skipping 21 sessions."
                           if kind == "xs_momentum" else "Long only. Average 25 trailing 250-session directions."),
            "spec":{"version":2, "name":name, "universe":{"symbols":symbols, "timeframe":"1d"},
                    "constraints":{"allow_short":False},
                    "forecast":{"rules":[{"type":kind,"params":params}]}},
        })
    from .strategies.seasonal import SEASONAL
    for kind, name in SEASONAL.items():
        catalog.append({
            "id":"builtin_"+kind, "name":name, "tags":["forecast","seasonal","india"],
            "description":("Prior-year same-month winners vs losers." if kind == "monthly_momentum"
                           else "Buy prior year losers and short winners for one month.") +
                          " Simulated borrow only; weak historical persistence.",
            "spec":{"version":2,"name":name,
                    "universe":{"symbols":["RELIANCE","TCS","INFY","HDFCBANK"],"timeframe":"1d"},
                    "constraints":{"allow_short":True},
                    "forecast":{"rules":[{"type":kind,"params":{"count":1,"gross":.8}}]}},
        })
    for item in catalog:
        item["spec"].setdefault("execution", {"fill": "next_open"})
        item["spec"] = validate_spec(item["spec"])
        item["source"] = "builtin"
        item["is_public"] = True
        item["likes"] = item.get("likes", 0)
        item["forks"] = item.get("forks", 0)
    return catalog


def get_builtin(strategy_id: str) -> Dict[str, Any]:
    for item in builtin_strategies():
        if item["id"] == strategy_id:
            return item
    raise KeyError(f"Unknown builtin strategy: {strategy_id}")


def filter_library(items: List[Dict[str, Any]], tag: str = None, q: str = None) -> List[Dict[str, Any]]:
    out = items
    if tag:
        tag_l = tag.lower()
        out = [i for i in out if tag_l in [t.lower() for t in (i.get("tags") or [])]]
    if q:
        ql = q.lower()
        out = [
            i for i in out
            if ql in (i.get("name") or "").lower()
            or ql in (i.get("description") or "").lower()
        ]
    return out
