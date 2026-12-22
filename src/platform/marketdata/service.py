"""High-level market frame loading for paper / backtest / API routes."""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from typing import Any, Dict, Optional

import pandas as pd
import requests

from .. import limits
from .base import IST, MarketDataError, ist, normalize_ohlcv
from .factory import choose_provider, get_adapter, list_providers


@dataclass
class MarketDataRequest:
    """Normalized request for OHLCV used by paper + DSL backtest."""

    source: str = "auto"  # auto | csv | live
    provider: Optional[str] = None  # csv | yahoo | kite | angel | auto
    symbol: Optional[str] = None
    timeframe: str = "1d"
    lookback: int = 180
    start: Optional[str] = None
    end: Optional[str] = None
    adjusted: bool = True
    full_csv: bool = False

    def __post_init__(self):
        self.lookback = limits.bounded_int(self.lookback, "lookback", limits.MAX_PANEL_BARS)
        if self.source not in ("live", "auto", "csv", "replay", "historical", "yahoo", "kite", "angel"):
            raise ValueError("Unknown market data source")
        if not isinstance(self.adjusted, bool):
            raise ValueError("adjusted must be true or false")
        first = ist(self.start) if self.start is not None else None
        last = ist(self.end, end=True) if self.end is not None else pd.Timestamp.now(tz=IST)
        if first is not None and first > last:
            raise ValueError("start must not be later than end")

    @classmethod
    def from_mapping(cls, data: Optional[dict], *, spec: Optional[dict] = None) -> "MarketDataRequest":
        data = data or {}
        universe = (spec or {}).get("universe") or {}
        symbols = universe.get("symbols") or []
        symbol = (
            data.get("symbol")
            or data.get("ticker")
            or (symbols[0] if symbols else None)
            or os.environ.get("MARKET_DATA_SYMBOL")
            or "RELIANCE"
        )
        timeframe = (
            data.get("timeframe")
            or universe.get("timeframe")
            or os.environ.get("MARKET_DATA_TIMEFRAME")
            or "1d"
        )
        source = (data.get("data_source") or data.get("source") or os.environ.get("MARKET_DATA_SOURCE") or "auto")
        provider = data.get("provider") or data.get("market_data_provider")
        if provider and str(provider).lower() not in ("auto", "csv", "yahoo", "kite", "angel"):
            raise ValueError("Unknown market data provider")
        lookback = data.get("lookback", os.environ.get("MARKET_DATA_LOOKBACK") or 180)
        adjusted = data.get("adjusted", True)
        if isinstance(adjusted, str) and adjusted.lower() in ("true", "false"):
            adjusted = adjusted.lower() == "true"
        return cls(
            source=str(source).lower(),
            provider=(str(provider).lower() if provider else None),
            symbol=str(symbol).strip().upper() if symbol else None,
            timeframe=str(timeframe).lower(),
            lookback=lookback,
            start=data.get("start"),
            end=data.get("end"),
            adjusted=adjusted,
            full_csv="lookback" not in data,
        )

    def to_meta(self) -> Dict[str, Any]:
        return asdict(self)


def _is_live(req: MarketDataRequest) -> bool:
    if req.source in ("live", "yahoo", "kite", "angel"):
        return True
    if req.source in ("csv", "replay", "historical"):
        return False
    # auto
    provider = choose_provider(req.provider)
    if provider == "csv":
        return False
    env_source = (os.environ.get("MARKET_DATA_SOURCE") or "auto").strip().lower()
    if env_source == "live":
        return True
    # Explicit provider other than csv implies live intent.
    if req.provider and req.provider not in ("auto", "csv"):
        return True
    return False


def resolve_provider(req: MarketDataRequest) -> str:
    """Resolve auto before deciding whether a panel is independent."""
    if not _is_live(req):
        return "csv"
    provider = req.source if req.source in ("yahoo", "kite", "angel") else choose_provider(req.provider)
    return "yahoo" if provider == "csv" else provider


@limits.bounded
def load_market_frame(req: MarketDataRequest, *, frame=None) -> tuple[pd.DataFrame, Dict[str, Any]]:
    """Load one series and report the actual basis, coverage and as-of flags."""
    from ..data.quality import flag_bars

    provider = "injected" if frame is not None else resolve_provider(req)
    live = provider not in ("csv", "injected")
    if live and not req.symbol:
        raise MarketDataError("symbol is required for live market data")
    if frame is not None:
        from .csv_replay import CsvReplayAdapter
        adapter = CsvReplayAdapter(frame_loader=lambda: frame)
    else:
        adapter = get_adapter(provider)
    count = req.lookback if provider != "csv" or not req.full_csv else 0
    options = {"adjusted": req.adjusted} if provider == "yahoo" else {}
    try:
        df = adapter.fetch_ohlcv(req.symbol or "", timeframe=req.timeframe, lookback=count,
                                 start=req.start, end=req.end, **options)
    except requests.RequestException as exc:
        raise limits.ProviderUnavailable(f"{provider} request failed") from exc
    if df is None or df.empty:
        raise limits.InsufficientData("No bars in the requested window")
    df = normalize_ohlcv(df, symbol=req.symbol)
    if count:
        df = df.tail(count).reset_index(drop=True)
    limits.bounded_int(len(df), "bars", limits.MAX_PANEL_BARS)
    dataset_timeframe = None
    if provider == "csv":
        from ...api_server import get_dataset_timeframe
        dataset_timeframe = get_dataset_timeframe()
    tf = dataset_timeframe or req.timeframe
    if provider != "csv" and tf == "1d" and df.date.dt.normalize().duplicated().any():
        raise MarketDataError("Provider returned conflicting daily sessions")
    df = flag_bars(df, symbol=req.symbol, timeframe=tf)
    shortfall = max(count - len(df), 0)
    warnings = ["History may be revised; current membership can introduce survivorship bias."]
    adjusted = options.get("adjusted")
    if adjusted is None:
        warnings.append("Adjustment basis and action history are unknown.")
    elif adjusted:
        warnings.append("Adjusted research prices are not executable share prices.")
    else:
        warnings.append("Yahoo unadjusted mode does not guarantee pre-split originals.")
    if shortfall:
        warnings.append(f"History shortfall: {shortfall} requested bars unavailable.")
    flags = sorted({flag for row in df["flags"] for flag in row})
    if flags:
        warnings.append("Observed quality flags: " + ", ".join(flags))
    actions = []
    for name in ("split", "dividend"):
        if name in df:
            for row in df.loc[df[name].fillna(0).ne(0), ["date", name]].itertuples(index=False):
                actions.append({"date": row[0].isoformat(), name: float(row[1])})
    first, last = df.date.iloc[0], df.date.iloc[-1]
    vintage = pd.Timestamp.now(tz=IST)
    meta = {
        **req.to_meta(),
        "resolved_source": "live" if live else provider,
        "resolved_provider": adapter.name if frame is None else provider,
        "bars": len(df),
        "supports_live": adapter.supports_live,
        "dataset_timeframe": dataset_timeframe,
        "basis": "unknown" if adjusted is None else ("adjusted" if adjusted else "unadjusted"),
        "adjusted": adjusted,
        "vintage": vintage.isoformat(), "as_of": last.isoformat(),
        "actions": actions, "warnings": warnings,
        "coverage": {"start": first.isoformat(), "end": last.isoformat(), "requested": count or None,
                     "actual": len(df), "shortfall": shortfall, "sessions": df.date.dt.normalize().nunique(),
                     "quarantined": int((~df.tradable).sum())},
    }
    return df, meta


def provider_status() -> Dict[str, Any]:
    """Describe configured providers without exposing secret values."""
    rows = []
    for item in list_providers():
        creds = item["credentials"]
        present = {name: bool(os.environ.get(name)) for name in creds} if creds else {}
        rows.append(
            {
                **item,
                "credentials_present": present,
                "ready": True
                if not creds
                else all(present.values())
                if item["id"] != "angel"
                else bool(
                    os.environ.get("ANGEL_API_KEY")
                    and (
                        os.environ.get("ANGEL_JWT_TOKEN")
                        or (
                            os.environ.get("ANGEL_CLIENT_CODE")
                            and os.environ.get("ANGEL_PASSWORD")
                        )
                    )
                ),
            }
        )
    return {
        "default_provider": choose_provider(),
        "default_source": (os.environ.get("MARKET_DATA_SOURCE") or "auto").lower(),
        "providers": rows,
    }
