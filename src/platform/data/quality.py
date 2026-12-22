"""As-of warnings and signal eligibility; never retroactively clean prior rows."""

from datetime import time, timedelta

import numpy as np
import pandas as pd

from ..marketdata.symbols import is_index

CALENDAR = "NSE-CM-2026/71775+72260+72349+76941"
HOLIDAYS = {
    "0115", "0126", "0303", "0326", "0331", "0403", "0414", "0501",
    "0528", "0626", "0914", "1002", "1020", "1110", "1124", "1225",
}
SPECIAL = {"0201": time(9, 15), "1108": time(14, 20)}


def session_hours(day):
    if day.year != 2026:
        raise ValueError("Unverified exchange calendar")
    key = day.strftime("%m%d")
    if key in SPECIAL:
        return SPECIAL[key], time(15, 30)
    if day.weekday() < 5 and key not in HOLIDAYS:
        return time(9, 15), time(15, 30)


def adjacent(day, direction):
    if direction not in (-1, 1):
        raise ValueError("Expected next or previous session")
    while True:
        day += timedelta(days=direction)
        if session_hours(day):
            return day


def daily_checks(frame, meta, day, symbol):
    """Check the decision and its predecessor; never bridge a missing close."""
    dates = pd.DatetimeIndex(frame.date)
    if dates.tz:
        dates = dates.tz_convert("Asia/Kolkata")
    if (len(dates) < 2 or not dates.is_monotonic_increasing or dates.normalize().has_duplicates
            or dates[-1].date() != day or dates[-2].date() != adjacent(day, -1)):
        raise ValueError("Stale close or missing exchange session")
    last = frame.iloc[-1]
    if not last.get("tradable", True) or last.high == last.low or not 0 < last.low <= last.close <= last.high:
        raise ValueError("Locked or quarantined close")
    if any(pd.Timestamp(a["date"]).date() == day for a in meta.get("actions", [])) or any(
        pd.notna(last.get(key)) and last[key] != 0 for key in ("split", "dividend")
    ):
        raise ValueError("Review corporate action before planning")
    return {
        "symbol": symbol,
        "close": float(last.close),
        "basis": meta.get("basis", "unknown"),
        "vintage": meta.get("vintage"),
        "provider": meta.get("resolved_provider"),
        "warnings": list(last.get("flags", []))
        + (
            ["Unknown price basis or action history"]
            if meta.get("basis", "unknown") == "unknown"
            else ["Adjusted simulation prices"]
            if meta.get("adjusted")
            else []
        ),
    }


def flag_bars(frame, *, symbol, timeframe="1d", holidays=()):
    """Input is a single normalized IST series. Flags are evidence, not proof."""
    out = frame.copy()
    prices = out[["open", "high", "low", "close"]]
    valid = (np.isfinite(prices) & prices.gt(0)).all(axis=1)
    valid &= out.high.ge(prices.max(axis=1)) & out.low.le(prices.min(axis=1))
    date = out.date.dt.normalize()
    overnight = date.diff().gt(pd.Timedelta(0))
    close = out.close.where(valid)
    prev = close.shift()
    returns = close.pct_change(fill_method=None)
    trailing = returns.shift().rolling(60, min_periods=20)
    spike = (returns - trailing.mean()).abs() > 10 * trailing.std().clip(lower=1e-8)
    jump = overnight & (out.open / prev - 1).abs().gt(.20 + 1e-12)
    locked = out.high.eq(out.low) & returns.abs().ge(.019)
    repeated = prices.eq(prices.shift()).all(axis=1)
    stale = repeated & (repeated.shift(fill_value=False) | out.volume.eq(0))
    daily = timeframe in ("1d", "day", "daily")
    holiday = date.dt.weekday.ge(5) | date.dt.date.isin(holidays)
    if daily:
        gap = date.diff().dt.days.gt(1) & ~(
            date.dt.weekday.eq(0) & date.diff().dt.days.eq(3))
    elif timeframe.endswith(("m", "h")) and timeframe[:-1].isdigit():
        duration = pd.Timedelta(timeframe.replace("m", "min"))
        gap = ~overnight & out.date.diff().gt(duration)
    else:
        gap = pd.Series(False, index=out.index)
    missing = ~np.isfinite(out.volume)
    zero = out.volume.eq(0)
    flags = {
        "invalid_ohlc": ~valid, "missing_volume": missing, "zero_volume": zero,
        "negative_volume": out.volume.lt(0), "stale": stale, "holiday": holiday,
        "gap_or_holiday": gap, "overnight_jump": jump, "return_spike": spike,
        "possible_circuit_lock": locked,
    }
    out["flags"] = [[name for name, hit in zip(flags, row) if hit] for row in zip(*flags.values())]
    # A clean, independent next observation may resume signals, never revise
    # the anomalous bar. Index quotes need not have traded volume.
    suspect = ~valid | stale | holiday | locked | spike | jump | out.volume.lt(0)
    if not is_index(symbol):
        suspect |= missing | zero
    out["tradable"] = ~suspect
    return out


def bar_tradable(row):
    """Missing flags stay eligible so legacy frames keep their old clock."""
    if "tradable" not in row:
        return True
    value = row["tradable"]
    return bool(value) if pd.notna(value) else False


def last_tradable_row(frame):
    if frame is None or frame.empty:
        return None
    if "tradable" not in frame:
        return frame.iloc[-1]
    eligible = frame.loc[frame["tradable"].fillna(False).astype(bool)]
    return None if eligible.empty else eligible.iloc[-1]
