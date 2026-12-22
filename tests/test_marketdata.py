"""Tests for India market-data adapters and wiring."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp()}/marketdata-test.db"
# Keep provider selection deterministic for unit tests
os.environ.pop("MARKET_DATA_PROVIDER", None)
os.environ.pop("MARKET_DATA_SOURCE", None)
os.environ.pop("KITE_API_KEY", None)
os.environ.pop("KITE_ACCESS_TOKEN", None)
os.environ.pop("ANGEL_API_KEY", None)

from src.platform.marketdata.base import MarketDataError, normalize_ohlcv
from src.platform.marketdata.symbols import to_yahoo_ticker, split_exchange_symbol
from src.platform.marketdata.factory import choose_provider, get_adapter
from src.platform.marketdata.service import MarketDataRequest, load_market_frame
from src.platform.marketdata.csv_replay import CsvReplayAdapter
from src.platform.db import init_db, get_session
from src.platform.auth import register_user
from src.platform.library import builtin_strategies
from src.platform.paper import start_paper_session, step_paper_session
from src.data_loader import load_sample_data


def _synthetic_ohlcv(n: int = 30) -> pd.DataFrame:
    dates = pd.date_range("2024-01-01", periods=n, freq="B")
    close = pd.Series(range(100, 100 + n), dtype=float)
    return pd.DataFrame(
        {
            "date": dates,
            "open": close - 0.5,
            "high": close + 1,
            "low": close - 1,
            "close": close,
            "volume": 1000,
        }
    )


class TestSymbols(unittest.TestCase):
    def test_yahoo_equity_and_index(self):
        self.assertEqual(to_yahoo_ticker("RELIANCE"), "RELIANCE.NS")
        self.assertEqual(to_yahoo_ticker("NSE:TCS"), "TCS.NS")
        self.assertEqual(to_yahoo_ticker("NIFTY"), "^NSEI")
        self.assertEqual(split_exchange_symbol("SBIN.BO"), ("BSE", "SBIN"))


class TestNormalize(unittest.TestCase):
    def test_normalize_yahoo_style(self):
        raw = pd.DataFrame(
            {
                "Date": ["2024-01-02", "2024-01-03"],
                "Open": [10, 11],
                "High": [12, 13],
                "Low": [9, 10],
                "Close": [11, 12],
                "Volume": [100, 200],
            }
        )
        out = normalize_ohlcv(raw, symbol="RELIANCE")
        self.assertEqual(list(out.columns)[:5], ["date", "open", "high", "low", "close"])
        self.assertEqual(out.iloc[-1]["symbol"], "RELIANCE")


class TestFactory(unittest.TestCase):
    def test_default_is_csv(self):
        self.assertEqual(choose_provider(), "csv")
        self.assertEqual(get_adapter().name, "csv")

    def test_env_provider_yahoo(self):
        with patch.dict(os.environ, {"MARKET_DATA_PROVIDER": "yahoo"}, clear=False):
            self.assertEqual(choose_provider(), "yahoo")

    def test_auto_live_prefers_yahoo_without_broker(self):
        with patch.dict(os.environ, {"MARKET_DATA_SOURCE": "live"}, clear=False):
            self.assertEqual(choose_provider("auto"), "yahoo")

    def test_kite_when_credentials(self):
        with patch.dict(
            os.environ,
            {
                "KITE_API_KEY": "k",
                "KITE_ACCESS_TOKEN": "t",
                "MARKET_DATA_PROVIDER": "auto",
                "MARKET_DATA_SOURCE": "auto",
            },
            clear=False,
        ):
            self.assertEqual(choose_provider(), "kite")


class TestCsvAndService(unittest.TestCase):
    def test_csv_adapter_and_request(self):
        sample = load_sample_data()
        adapter = CsvReplayAdapter(frame_loader=lambda: sample)
        df = adapter.fetch_ohlcv("TEST", lookback=50)
        self.assertLessEqual(len(df), 50)
        self.assertIn("close", df.columns)

    def test_load_live_uses_mock_adapter(self):
        frame = _synthetic_ohlcv()

        class FakeYahoo:
            name = "yahoo"
            supports_live = True

            def fetch_ohlcv(self, symbol, **kwargs):
                out = frame.copy()
                out["symbol"] = symbol
                return out

        req = MarketDataRequest(source="live", provider="yahoo", symbol="RELIANCE", lookback=30)
        with patch("src.platform.marketdata.service.get_adapter", return_value=FakeYahoo()):
            df, meta = load_market_frame(req)
        self.assertEqual(meta["resolved_provider"], "yahoo")
        self.assertEqual(meta["resolved_source"], "live")
        self.assertEqual(len(df), 30)


class TestYahooAdapterUnit(unittest.TestCase):
    def test_yahoo_fetch_mocked(self):
        from src.platform.marketdata.yahoo import YahooIndiaAdapter

        hist = _synthetic_ohlcv().set_index("date")
        hist = hist.rename(
            columns={
                "open": "Open",
                "high": "High",
                "low": "Low",
                "close": "Close",
                "volume": "Volume",
            }
        )

        class FakeTicker:
            def history(self, **kwargs):
                return hist

        class FakeYf:
            @staticmethod
            def Ticker(symbol):
                return FakeTicker()

        with patch.dict(sys.modules, {"yfinance": FakeYf}):
            adapter = YahooIndiaAdapter()
            df = adapter.fetch_ohlcv("RELIANCE", timeframe="1d", lookback=10)
        self.assertEqual(len(df), 10)
        self.assertAlmostEqual(float(df.iloc[-1]["close"]), 129.0)


class TestPaperLiveWait(unittest.TestCase):
    def setUp(self):
        init_db()
        self.db = get_session()

    def tearDown(self):
        self.db.close()

    def test_live_exhaust_waits(self):
        user = register_user(self.db, "livewait@example.com", "secret12")
        df = _synthetic_ohlcv(8)
        spec = builtin_strategies()[0]["spec"]
        session = start_paper_session(
            self.db,
            user.id,
            df,
            spec,
            market_meta={"resolved_source": "live", "resolved_provider": "yahoo", "symbol": "RELIANCE"},
        )
        out = step_paper_session(self.db, session, df, bars=100, exhaust_completes=False)
        self.assertEqual(out["status"], "active")
        self.assertTrue(out.get("waiting_for_bar"))


class TestKiteAdapterUnit(unittest.TestCase):
    def test_kite_requires_credentials(self):
        from src.platform.marketdata.kite import KiteIndiaAdapter

        with self.assertRaises(MarketDataError):
            KiteIndiaAdapter(api_key="", access_token="")

    def test_kite_historical_mocked(self):
        from src.platform.marketdata.kite import KiteIndiaAdapter

        adapter = KiteIndiaAdapter(api_key="k", access_token="t")
        candles = [
            ["2024-01-02T00:00:00+0530", 10, 12, 9, 11, 100],
            ["2024-01-03T00:00:00+0530", 11, 13, 10, 12, 120],
        ]

        def fake_request(path, params=None):
            if path.startswith("/quote"):
                return {"status": "success", "data": {"NSE:RELIANCE": {"instrument_token": 738561}}}
            if path.startswith("/instruments/historical"):
                return {"status": "success", "data": {"candles": candles}}
            return {"status": "success", "data": {}}

        with patch.object(adapter, "_request", side_effect=fake_request):
            df = adapter.fetch_ohlcv("RELIANCE", timeframe="1d", lookback=10)
        self.assertEqual(len(df), 2)
        self.assertEqual(float(df.iloc[-1]["close"]), 12.0)

    def test_kite_quote_mocked(self):
        from src.platform.marketdata.kite import KiteIndiaAdapter

        adapter = KiteIndiaAdapter(api_key="k", access_token="t")

        def fake_request(path, params=None):
            self.assertTrue(path.startswith("/quote"))
            return {
                "status": "success",
                "data": {
                    "NSE:RELIANCE": {
                        "last_price": 110.5,
                        "timestamp": "2026-12-15 09:25:00",
                        "volume": 1200,
                        "upper_circuit_limit": 120,
                        "lower_circuit_limit": 90,
                        "ohlc": {"open": 109, "high": 111, "low": 108, "close": 110},
                    }
                },
            }

        with patch.object(adapter, "_request", side_effect=fake_request):
            quote = adapter.get_quote("RELIANCE")
        self.assertEqual(quote["last"], 110.5)
        self.assertEqual(quote["upper_circuit"], 120)
        self.assertEqual(quote["date"], "2026-12-15 09:25:00")


if __name__ == "__main__":
    unittest.main()
