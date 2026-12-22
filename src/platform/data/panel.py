"""Outer-align observations without inventing tradable prices or returns."""

from dataclasses import dataclass, replace

import pandas as pd

from .. import limits
from ..marketdata import service
from ..marketdata.base import IST, MarketDataError
from ..marketdata.symbols import clean_symbol, split_exchange_symbol


def validate_symbols(symbols):
    if not isinstance(symbols, list) or not symbols:
        raise ValueError("Provide a non-empty list of symbols.")
    limits.bounded_int(len(symbols), "symbols", limits.MAX_PANEL_SYMBOLS)
    if any(not isinstance(s, str) or not s.strip() or len(s) > 64 for s in symbols):
        raise ValueError("Each symbol must be a non-empty string of at most 64 characters.")
    names = [clean_symbol(s) for s in symbols]
    instruments = {split_exchange_symbol(s) for s in names}
    if len(instruments) != len(names) or any(not (exchange and name) for exchange, name in instruments):
        raise ValueError("Supply distinct instruments, without duplicate symbols or aliases.")
    return names


@dataclass
class Panel:
    symbols: list[str]
    index: pd.DatetimeIndex
    open: pd.DataFrame
    high: pd.DataFrame
    low: pd.DataFrame
    close: pd.DataFrame
    volume: pd.DataFrame
    meta: dict
    available: pd.DataFrame
    tradable: pd.DataFrame
    _observed: dict[str, pd.DataFrame]
    shared_series: bool = False

    def frame(self, symbol: str) -> pd.DataFrame:
        """Return only this instrument's own bars, including quality flags."""
        if symbol not in self._observed:
            raise limits.InsufficientData(self.meta[symbol]["error"])
        return self._observed[symbol].copy()

    def returns(self) -> pd.DataFrame:
        return self.close.pct_change(fill_method=None)


def load_panel(symbols: list[str], *, source="auto", provider=None, timeframe="1d", lookback=500,
               start=None, end=None, adjusted=True, frames: dict[str, pd.DataFrame] | None = None) -> Panel:
    """Independent panel. Injected frames replace providers entirely, even on a miss."""
    req = service.MarketDataRequest.from_mapping(dict(
        source=source, provider=provider, timeframe=timeframe, lookback=lookback,
        start=start, end=end, adjusted=adjusted,
    ))
    return panel_for_request(symbols, req, frames=frames)


@limits.bounded
def panel_for_request(symbols, req, *, frames=None, watchlist_replay=False) -> Panel:
    names = validate_symbols(symbols)
    limits.check_work(len(names), req.lookback)
    provider = "injected" if frames is not None else service.resolve_provider(req)
    shared = provider == "csv" and len(names) > 1
    explicit_csv = req.source in ("csv", "historical", "replay") or req.provider == "csv"
    if shared and not (watchlist_replay and explicit_csv):
        raise ValueError("Choose a per-symbol provider. Shared CSV is only for explicit watchlist replay.")

    observed, meta = {}, {}
    index = None
    unavailable = False
    if frames is not None:
        frames = {clean_symbol(s): frame for s, frame in frames.items()}
    for name in names:
        limits.remaining()
        try:
            request = replace(req, symbol=name, full_csv=False)
            if frames is None:
                frame, info = service.load_market_frame(request)
            else:
                source = frames.get(name)
                if source is None or source.empty:
                    raise limits.InsufficientData(f"No observations for {name}")
                frame, info = service.load_market_frame(request, frame=source)
            if info["resolved_provider"] == "csv" and len(names) > 1 and not shared:
                raise ValueError("Unexpected shared CSV instead of an independent feed.")
            if frame.empty:
                raise limits.InsufficientData(f"No valid OHLC observations for {name}")
            if not shared and "symbol" in frame and not frame.symbol.astype(str).str.upper().eq(name).all():
                raise MarketDataError(f"Returned series does not match {name}")
        except (limits.InsufficientData, limits.ProviderUnavailable, MarketDataError) as exc:
            unavailable |= isinstance(exc, limits.ProviderUnavailable)
            meta[name] = {"resolved_provider": provider, "error": str(exc), "bars": 0,
                          "status": getattr(exc, "status", 422)}
            continue
        dates = pd.DatetimeIndex(frame.date)
        if not dates.is_unique:
            raise MarketDataError(f"Duplicate timestamps for {name}")
        index = dates if index is None else index.union(dates)
        limits.bounded_int(len(index), "union bars", limits.MAX_PANEL_BARS)
        meta[name] = info
        observed[name] = frame.reset_index(drop=True)

    if not observed and not watchlist_replay:
        error = limits.ProviderUnavailable if unavailable else limits.InsufficientData
        raise error("; ".join(f"{name}: {meta[name]['error']}" for name in names))

    index = index.sort_values() if observed else pd.DatetimeIndex([], tz=IST)
    return align_panel(names, index, observed, meta, shared, watchlist_replay)


def align_panel(names, index, observed, meta, shared=False, watchlist_replay=False):
    """Rebuild an outer panel from quality-checked provider or checkpoint rows."""
    indexed = {name: frame.set_index("date") for name, frame in observed.items()}

    def align(column):
        return pd.DataFrame({s: f[column] for s, f in indexed.items()}, index=index, columns=names)

    fields = {key: align(key).astype(float) for key in ("open", "high", "low", "close", "volume")}
    valid = pd.DataFrame({
        s: ~f["flags"].map(lambda flags: "invalid_ohlc" in flags) for s, f in indexed.items()
    }, index=index, columns=names).eq(True)
    if not watchlist_replay and not valid.to_numpy().any():
        raise limits.InsufficientData("No valid OHLC observations.")
    for key in ("open", "high", "low", "close"):
        fields[key] = fields[key].where(valid)
    return Panel(symbols=names, index=index, meta=meta, available=valid,
                 tradable=align("tradable").eq(True) & valid, _observed=observed,
                 shared_series=shared, **fields)
