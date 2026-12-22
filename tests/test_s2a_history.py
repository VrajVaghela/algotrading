"""Offline provider contracts: no external feeds or broker orders."""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np
import pandas as pd
import requests

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/history.db")

from causality import assert_prefix_invariant

from src.api_server import app
from src.backtest_engine import run_backtest
from src.platform import limits
from src.platform.auth import register_user
from src.platform.broker.base import BrokerError
from src.platform.data.quality import flag_bars
from src.platform.db import get_session, init_db
from src.platform.dsl import default_spec
from src.platform.dsl_strategy import DSLStrategy
from src.platform.marketdata.angel import AngelIndiaAdapter
from src.platform.marketdata.base import MarketDataError, normalize_ohlcv
from src.platform.marketdata.kite import KiteIndiaAdapter
from src.platform.marketdata.symbols import to_kite_instrument, to_yahoo_ticker
from src.platform.marketdata.yahoo import YahooIndiaAdapter
from src.platform.optimize import walk_forward
from src.platform.paper import (
    require_live_market,
    start_paper_session,
    step_paper_session,
)
from src.platform.routes import _frame_for_session
from src.platform.web import json_safe


def frame(n=3):
    price = np.arange(100., 100. + n)
    return pd.DataFrame(dict(date=pd.bdate_range("2001-01-01", periods=n), open=price,
                             high=price + 2, low=price - 2, close=price, volume=100.))


class History(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        self.hist = Mock()
        self.enterContext(patch.dict(sys.modules, {"yfinance": Mock(Ticker=Mock(
            return_value=Mock(history=self.hist)))}))

    def test_vix_data_only(self):
        for alias in ("INDIAVIX", "^INDIAVIX", "INDIA VIX", "NSE:INDIA VIX"):
            self.assertEqual(to_yahoo_ticker(alias), "^INDIAVIX")
            self.assertEqual(to_kite_instrument(alias), ("NSE", "INDIA VIX"))
            with self.assertRaises(BrokerError):
                require_live_market({"resolved_source": "live", "symbol": alias})
        with self.assertRaises(BrokerError):
            require_live_market({"resolved_source": "live", "symbol": "INFY", "adjusted": True})

    def test_yahoo_sessions_and_split(self):
        raw = frame().set_index("date")
        raw.columns = ["Open", "High", "Low", "Close", "Volume"]
        raw["Adj Close"] = [50., 101., 102.]
        raw["Stock Splits"] = [0., 2., 0.]
        self.hist.return_value = raw
        for adjusted, expected in ((True, [50, 51, 49, 50]), (False, [100, 102, 98, 100])):
            resp = self.client.get("/api/marketdata/ohlcv", query_string={
                "provider": "yahoo", "adjusted": str(adjusted).lower(), "lookback": 1500})
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json
            bar = body["bars"][0]
            self.assertEqual([bar[k] for k in ("open", "high", "low", "close")], expected)
            meta = body["meta"]
            self.assertEqual(meta["adjusted"], adjusted)
            self.assertEqual(meta["resolved_provider"], "yahoo")
            self.assertIn("+05:30", meta["coverage"]["start"])
            self.assertEqual(meta["coverage"]["shortfall"], 1497)
            self.assertTrue(meta["warnings"])
            self.assertEqual(meta["actions"][0]["split"], 2)
            self.assertEqual(self.hist.call_args.kwargs["period"], "10y")
            self.assertEqual(self.hist.call_args.kwargs["auto_adjust"], adjusted)
        raw.loc[raw.index[0], "Adj Close"] = np.nan
        with self.assertRaises(MarketDataError):
            YahooIndiaAdapter().fetch_ohlcv("INFY", adjusted=True)

    def test_max_period_and_limit(self):
        self.hist.return_value = frame(5004)
        resp = self.client.post("/api/marketdata/ohlcv", json={
            "provider": "yahoo", "lookback": 5000, "limit": 2})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.hist.call_args.kwargs["period"], "max")
        self.assertTrue(self.hist.call_args.kwargs["auto_adjust"])
        self.assertEqual(resp.json["count"], 5000)
        self.assertEqual(len(resp.json["bars"]), 2)
        self.assertTrue(resp.json["meta"]["response_truncated"])
        self.assertEqual(resp.json["meta"]["coverage"]["shortfall"], 0)

    def test_caps_validation_and_json(self):
        for fields, status in (({"lookback": 5001}, 413), ({"limit": 5001}, 413),
                               ({"adjusted": "maybe"}, 400), ({"lookback": -1}, 400),
                               ({"start": "bad"}, 400), ({"lookback": 2.5}, 400)):
            resp = self.client.post("/api/marketdata/ohlcv", json={"provider": "yahoo", **fields})
            self.assertEqual(resp.status_code, status, resp.text)
        self.hist.assert_not_called()
        with self.assertRaises(limits.LimitExceeded):
            limits.check_work(5000, 11, 10)
        value = json_safe({"bad": [np.inf, np.float32(-np.inf), np.nan, pd.NA], "n": np.int64(2)})
        self.assertEqual(json.loads(json.dumps(value, allow_nan=False)), {"bad": [None]*4, "n": 2})

    def test_normalize_duplicates(self):
        raw = frame()
        dup = pd.concat([raw, raw.iloc[:1]], ignore_index=True)
        self.assertEqual(len(normalize_ohlcv(dup)), 3)
        dup.loc[3, "high"] += 1
        with self.assertRaisesRegex(MarketDataError, "conflict"):
            normalize_ohlcv(dup)

        raw.loc[1, "date"] = raw.date.iloc[0] + pd.Timedelta(hours=1)
        self.hist.return_value = raw
        result = self.client.get("/api/marketdata/ohlcv?provider=yahoo")
        self.assertEqual(result.status_code, 400)
        self.assertIn("daily sessions", result.json["error"])

    def test_research_caps_before_execution(self):
        spec = default_spec()
        with patch("src.platform.optimize.run_backtest") as run:
            for path, fields in (("optimize", {"param_grid": {"a": list(range(10)), "b": list(range(6))}}),
                                 ("walk-forward", {"n_windows": 13})):
                response = self.client.post("/api/research/" + path, json={"spec": spec, **fields})
                self.assertEqual(response.status_code, 413, response.text)
            with self.assertRaises(limits.LimitExceeded):
                walk_forward(frame(5000), spec, mode="anchored", n_windows=12,
                             param_grid={"a": list(range(50))})
            run.assert_not_called()
        with patch.object(limits, "DEADLINE_SECONDS", 0):
            result = self.client.get("/api/marketdata/ohlcv?provider=yahoo")
            self.assertEqual(result.status_code, 503)
        self.hist.assert_not_called()

    def test_legacy_sessions_and_quotes_keep_raw_prices(self):
        self.hist.return_value = frame()
        for saved, adjusted in (({}, False), ({"adjusted": True}, True), ({"adjusted": False}, False)):
            session = Mock()
            session.meta.return_value = {"resolved_provider": "yahoo", "symbol": "INFY",
                                         "resolved_source": "live", **saved}
            _, meta = _frame_for_session(session)
            self.assertIs(self.hist.call_args.kwargs["auto_adjust"], adjusted)
            self.assertIs(meta["adjusted"], adjusted)
        YahooIndiaAdapter().get_quote("INFY")
        self.assertFalse(self.hist.call_args.kwargs["auto_adjust"])
        result = self.client.post("/api/research/sizing-preview", json={"provider": "yahoo"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json["market_data"]["basis"], "unadjusted")

    def test_invalid_is_auditable_but_not_a_trading_price(self):
        raw = frame()
        raw.loc[1, "close"] = np.inf
        self.hist.return_value = raw
        result = self.client.get("/api/marketdata/ohlcv?provider=yahoo")
        self.assertEqual(result.status_code, 200)
        self.assertIsNone(result.json["bars"][1]["close"])
        self.assertFalse(result.json["bars"][1]["tradable"])
        self.assertIn("invalid_ohlc", result.json["bars"][1]["flags"])
        response = self.client.post("/api/backtest/dsl", json={"provider": "yahoo", "spec": default_spec()})
        self.assertEqual(response.status_code, 400)
        self.hist.return_value = raw.iloc[:0]
        self.assertEqual(self.client.get("/api/marketdata/ohlcv?provider=yahoo").status_code, 422)

    def test_stale_holiday_and_possible_circuit(self):
        raw = frame(5)
        raw.loc[1:2, ["open", "high", "low", "close"]] = [100, 102, 98, 100]
        raw.loc[3, ["open", "high", "low", "close"]] = 105
        raw.loc[4, "date"] += pd.Timedelta(days=1)
        bars = flag_bars(normalize_ohlcv(raw), symbol="INFY")
        for i, flag in enumerate(("stale", "possible_circuit_lock", "holiday"), start=2):
            self.assertIn(flag, bars.at[i, "flags"])
            self.assertFalse(bars.at[i, "tradable"])

    def test_quality_and_causality(self):
        raw = frame(40)
        raw.loc[1, "volume"] = 0
        raw.loc[2, "volume"] = np.nan
        raw.loc[3, "high"] = 0
        raw.loc[30:, ["open", "high", "low", "close"]] *= 2
        raw["split"] = 0.
        raw.loc[35, "split"] = 2.
        def run(data, symbol="INFY"):
            return flag_bars(normalize_ohlcv(data, symbol=symbol), symbol=symbol)
        assert_prefix_invariant(run, raw, [2, 5, 29, 31, 35, 36])
        bars = run(raw)
        self.assertIn("zero_volume", bars.at[1, "flags"])
        self.assertIn("missing_volume", bars.at[2, "flags"])
        self.assertIn("invalid_ohlc", bars.at[3, "flags"])
        self.assertIn("overnight_jump", bars.at[30, "flags"])
        self.assertIn("return_spike", bars.at[30, "flags"])
        self.assertFalse(bars.at[1, "tradable"])
        self.assertTrue(run(raw, "INDIAVIX").at[1, "tradable"])
        strategy = DSLStrategy(spec=default_spec(indicators=[], entry={"long": "close > 200"},
                                                 exit={"long": "false"}))
        self.assertEqual(strategy.generate_signals(bars).at[30, "signal"], 0)

    def test_quarantined_print_does_not_stop_or_size(self):
        raw = frame(4)
        raw.loc[:, ["open", "high", "low", "close"]] = 100.
        raw.loc[2, ["open", "high", "low", "close"]] = 50.
        bars = flag_bars(normalize_ohlcv(raw), symbol="INFY")
        self.assertFalse(bars.at[2, "tradable"])
        self.assertIn("overnight_jump", bars.at[2, "flags"])
        self.assertIn("possible_circuit_lock", bars.at[2, "flags"])
        spec = default_spec(indicators=[], entry={"long": "close >= 100"}, exit={"long": "false"},
                            constraints={"allow_short": False, "stop_loss_pct": 10, "session": "NSE"})
        result = run_backtest(bars, DSLStrategy(spec=spec), stop_loss_pct=10, commission=0, slippage=0)
        stops = [t for t in result.trades if abs(t.exit_price - 50) < 1e-9]
        self.assertEqual(stops, [])
        self.assertTrue(any(abs(t.entry_price - 100) < 1e-9 for t in result.trades))
        self.assertEqual(result.equity_curve.iloc[2]["close"], 50)
        self.assertGreater(result.equity_curve.iloc[2]["equity"], 90000)
        init_db()
        db = get_session()
        self.addCleanup(db.close)
        owner = register_user(db, f"s2a-quarantine-{id(self)}@example.com", "password123")
        row = start_paper_session(db, owner.id, bars, spec, market_meta={"symbol": "INFY"})
        step_paper_session(db, row, bars, bars=3, exhaust_completes=False)
        db.refresh(row)
        fills = json.loads(row.fills_json)
        self.assertFalse(any(f.get("action") == "STOP" and abs(f.get("close", 0) - 50) < 1e-9 for f in fills))
        self.assertIsNotNone(json.loads(row.position_json))
        preview = raw.copy()
        preview.loc[3, ["open", "high", "low", "close"]] = 200.
        self.hist.return_value = preview
        sized = self.client.post("/api/research/sizing-preview", json={"provider": "yahoo", "mode": "percent_equity"})
        self.assertEqual(sized.status_code, 200, sized.text)
        self.assertNotEqual(sized.json["sizing"]["price"], 200)
        self.assertEqual(sized.json["sizing"]["price"], 100)

    def test_chunk_boundaries(self):
        self.enterContext(patch.dict(os.environ, ANGEL_API_KEY="fake", ANGEL_JWT_TOKEN="fake"))
        for provider, verb, token in ((KiteIndiaAdapter("fake", "fake"), "get", 1),
                                      (AngelIndiaAdapter(), "post", ("NSE", "1"))):
            windows = []
            def read(url, **kwargs):
                params = kwargs.get("params") or kwargs["json"]
                start = pd.Timestamp(params.get("from") or params["fromdate"])
                end = pd.Timestamp(params.get("to") or params["todate"])
                windows.append((start, end))
                rows = [[str(d), 10, 12, 9, 11, 100] for d in pd.bdate_range(start, end)]
                data = rows if verb == "post" else {"candles": rows}
                return Mock(status_code=200, json=lambda: {"status": True, "data": data})
            with patch.object(provider, "_resolve_token", return_value=token), \
                    patch("requests." + verb, side_effect=read), \
                    patch("src.platform.marketdata.history.time.sleep"):
                bars = provider.fetch_ohlcv("INFY", end="2025-05-02", lookback=5000)
            self.assertEqual(len(bars), 5000)
            self.assertTrue(bars.date.is_unique)
            self.assertTrue(bars.date.is_monotonic_increasing)
            self.assertGreaterEqual(len(windows), 4)
            self.assertTrue(all((end.date() - start.date()).days < 2000 for start, end in windows))
            self.assertTrue(all(windows[i][0].date() == windows[i+1][1].date()
                                for i in range(len(windows)-1)))

    def test_read_failures_bounded(self):
        with patch("requests.get", side_effect=[Mock(status_code=429), requests.Timeout(),
                                                requests.Timeout()]) as get, \
                patch("src.platform.marketdata.history.time.sleep"), \
                patch.object(KiteIndiaAdapter, "_resolve_token", return_value=1):
            with self.assertRaises(limits.ProviderUnavailable):
                KiteIndiaAdapter("fake", "fake").fetch_ohlcv("INFY")
            self.assertEqual(get.call_count, 3)

    def test_recovery_and_failed_second_window(self):
        row = ["2025-05-02", 10, 12, 9, 11, 100]
        ok = Mock(status_code=200, json=lambda: {"data": {"candles": [row]}})
        with patch.object(KiteIndiaAdapter, "_resolve_token", return_value=1), \
                patch("src.platform.marketdata.history.time.sleep"), \
                patch("requests.get", side_effect=[Mock(status_code=429), requests.Timeout(), ok,
                                                   ok, Mock(status_code=403)]) as get:
            kite = KiteIndiaAdapter("fake", "fake")
            self.assertEqual(len(kite.fetch_ohlcv("INFY", lookback=1, end=row[0])), 1)
            with self.assertRaises(limits.ProviderUnavailable):
                kite.fetch_ohlcv("INFY", lookback=5000, end=row[0])
            self.assertEqual(get.call_count, 5)
