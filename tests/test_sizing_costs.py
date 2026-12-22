"""Vol targeting, risk% sizing, stops, costs, and paper parity."""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp()}/sizing.db"
os.environ["JWT_SECRET"] = "unit-test-jwt-secret-not-for-production"

from src.backtest_engine import BacktestEngine, run_backtest
from src.data_loader import load_sample_data
from src.platform.auth import register_user
from src.platform.costs import estimate_costs, round_trip_cost_bps, round_trip_cost_fraction
from src.platform.db import get_session, init_db
from src.platform.dsl import DSLValidationError, default_spec, validate_spec
from src.platform.dsl_strategy import DSLStrategy
from src.platform.marketdata.service import MarketDataRequest
from src.platform.paper import start_paper_session, step_paper_session
from src.platform.risk import RiskConfig
from src.platform.sizing import (
    DAILY_VOL_DIVISOR,
    build_share_sizer,
    daily_instrument_vol_series,
    diversification_multiplier,
    preview_sizing,
    shares_risk_percent,
    shares_volatility_target,
)
from src.strategy import BaseStrategy, Signal


def _daily_ohlcv(n: int, close: float = 100.0, half_range: float = 1.0, start="2024-01-01") -> pd.DataFrame:
    dates = pd.date_range(start, periods=n, freq="B")
    closes = [close] * n
    return pd.DataFrame(
        {
            "date": dates,
            "open": closes,
            "high": [c + half_range for c in closes],
            "low": [c - half_range for c in closes],
            "close": closes,
            "volume": [1_000_000] * n,
        }
    )


def _with_closes(df: pd.DataFrame, closes, half_range: float = 0.5) -> pd.DataFrame:
    out = df.copy()
    out["close"] = list(closes)
    out["open"] = out["close"]
    out["high"] = out["close"] + half_range
    out["low"] = out["close"] - half_range
    return out


class AlwaysSignal(BaseStrategy):
    def __init__(self, signal: int, name: str = "always"):
        super().__init__(name=name)
        self._signal = signal

    def generate_signals(self, df: pd.DataFrame) -> pd.DataFrame:
        out = df.copy()
        out["signal"] = self._signal
        return out


class SignalAt(BaseStrategy):
    def __init__(self, buy_iloc: int, name: str = "signal_at"):
        super().__init__(name=name)
        self.buy_iloc = buy_iloc

    def generate_signals(self, df: pd.DataFrame) -> pd.DataFrame:
        out = df.copy()
        out["signal"] = Signal.HOLD.value
        if 0 <= self.buy_iloc < len(out):
            out.iloc[self.buy_iloc, out.columns.get_loc("signal")] = Signal.BUY.value
        return out


class TestSizingMath(unittest.TestCase):
    def test_vol_target_carvers_scalar(self):
        equity, price, atr = 1_000_000.0, 100.0, 2.0
        out = shares_volatility_target(equity, price, atr, 0.25)
        daily_cash = equity * 0.25 / DAILY_VOL_DIVISOR
        expected_shares = daily_cash / atr
        self.assertAlmostEqual(out.shares, expected_shares, places=6)
        self.assertLessEqual(out.equity_fraction, 1.0)

    def test_vol_target_accepts_percent_value(self):
        a = shares_volatility_target(100_000, 50, 1.0, 0.2)
        b = shares_volatility_target(100_000, 50, 1.0, 20)
        self.assertAlmostEqual(a.shares, b.shares, places=6)

    def test_vol_target_200_percent_not_double_normalized(self):
        preview = preview_sizing(
            mode="volatility_target", equity=100_000, price=50, value=200, atr=1.0, max_leverage=20
        )
        engine = shares_volatility_target(100_000, 50, 1.0, 200, max_leverage=20)
        self.assertAlmostEqual(preview.shares, engine.shares, places=6)
        twenty = shares_volatility_target(100_000, 50, 1.0, 20, max_leverage=20)
        self.assertAlmostEqual(preview.shares, twenty.shares * 10.0, places=5)

    def test_dsl_200_percent_matches_preview_via_riskconfig(self):
        # Reviewer: 100k equity, price 100, ATR 100, DSL value 200 → 125 shares, not 1.25
        df = _daily_ohlcv(6, close=100.0, half_range=50.0)
        spec = validate_spec(
            default_spec(
                sizing={"mode": "volatility_target", "value": 200, "atr_period": 1, "max_leverage": 10},
            )
        )
        risk = RiskConfig.from_spec(spec, timeframe="1d")
        shares = risk.share_sizer(df)(100_000, 100.0, 3)
        preview = preview_sizing(
            mode="volatility_target",
            equity=100_000,
            price=100.0,
            value=200,
            atr=100.0,
            max_leverage=10,
        )
        self.assertAlmostEqual(shares, 125.0, places=5)
        self.assertAlmostEqual(shares, preview.shares, places=5)

    def test_preview_honors_target_annual_vol_override(self):
        from src.api_server import app

        client = app.test_client()
        base = client.post(
            "/api/research/sizing-preview",
            json={
                "mode": "volatility_target",
                "equity": 100_000,
                "price": 100,
                "value": 10,
                "atr": 100,
                "max_leverage": 10,
            },
        )
        overridden = client.post(
            "/api/research/sizing-preview",
            json={
                "mode": "volatility_target",
                "equity": 100_000,
                "price": 100,
                "value": 10,
                "target_annual_vol": 0.25,
                "atr": 100,
                "max_leverage": 10,
            },
        )
        self.assertEqual(base.status_code, 200, base.get_json())
        self.assertEqual(overridden.status_code, 200, overridden.get_json())
        shares_10 = float(base.get_json()["sizing"]["shares"])
        shares_25 = float(overridden.get_json()["sizing"]["shares"])
        # value 10 is 10% unless the override of 25% wins
        self.assertGreater(shares_10, 0.0)
        self.assertAlmostEqual(shares_25 / shares_10, 0.25 / 0.10, places=5)
        self.assertAlmostEqual(shares_25, 100_000 * 0.25 / 16.0 / 100.0, places=5)

    def test_max_leverage_zero_is_flat(self):
        out = shares_volatility_target(100_000, 50, 1.0, 0.2, max_leverage=0.0)
        self.assertEqual(out.shares, 0.0)
        risk = shares_risk_percent(100_000, 50, 1.0, 1.0, max_leverage=0.0)
        self.assertEqual(risk.shares, 0.0)

    def test_risk_percent_vs_stop(self):
        out = shares_risk_percent(100_000, 50.0, 1.0, stop_distance=1.0)
        self.assertAlmostEqual(out.shares, 1000.0, places=6)
        self.assertAlmostEqual(out.detail["risk_amount"], 1000.0, places=6)

    def test_idm_two_uncorrelated(self):
        self.assertAlmostEqual(diversification_multiplier(2, 0.0), 2**0.5, places=5)

    def test_preview_percent_equity(self):
        out = preview_sizing(mode="percent_equity", equity=100_000, price=100, value=50)
        self.assertAlmostEqual(out.shares, 500.0, places=6)


class TestCosts(unittest.TestCase):
    def test_round_trip(self):
        self.assertAlmostEqual(round_trip_cost_fraction(0.001, 0.0005), 0.003, places=9)
        self.assertAlmostEqual(round_trip_cost_bps(0.001, 0.0005), 30.0, places=6)

    def test_half_spread_in_round_trip(self):
        # commission+slip+half-spread each side: 0.001+0.0005+0.0005 = 0.002; round trip 0.004
        self.assertAlmostEqual(round_trip_cost_fraction(0.001, 0.0005, 0.0005), 0.004, places=9)

    def test_annual_drag(self):
        est = estimate_costs(commission=0.001, slippage=0.0005, turnover_per_year=10)
        self.assertAlmostEqual(est.annual_drag_fraction, 0.03, places=9)


class TestLookaheadAndDailyVol(unittest.TestCase):
    def test_warmup_atr_not_backfilled(self):
        df = _daily_ohlcv(20)
        sizer = build_share_sizer("volatility_target", 20, df, atr_period=14, timeframe="1d")
        self.assertEqual(sizer(100_000, 100.0, 0), 0.0)
        self.assertGreater(sizer(100_000, 100.0, 14), 0.0)

    def test_future_bars_cannot_change_past_size(self):
        base = _daily_ohlcv(30, close=100.0, half_range=1.0)
        shocked = base.copy()
        shocked.loc[20:, "high"] = 180.0
        shocked.loc[20:, "low"] = 20.0
        shocked.loc[20:, "close"] = 40.0

        spec = validate_spec(
            default_spec(
                sizing={"mode": "volatility_target", "value": 20, "atr_period": 14, "max_leverage": 1.0},
                entry={"long": "close > 0"},
                exit={"long": "close < 0"},
            )
        )
        # Enter after ATR warm-up on an identical prefix
        class BuyAfterWarmup(BaseStrategy):
            def __init__(self):
                super().__init__(name="buy_after_warmup")

            def generate_signals(self, df):
                out = df.copy()
                out["signal"] = Signal.HOLD.value
                out.iloc[15, out.columns.get_loc("signal")] = Signal.BUY.value
                return out

        risk_a = RiskConfig.from_spec(spec, timeframe="1d")
        risk_b = RiskConfig.from_spec(spec, timeframe="1d")
        a = run_backtest(base, BuyAfterWarmup(), initial_capital=100_000, commission=0, slippage=0, risk=risk_a)
        b = run_backtest(shocked, BuyAfterWarmup(), initial_capital=100_000, commission=0, slippage=0, risk=risk_b)
        self.assertGreaterEqual(len(a.trades), 1)
        self.assertGreaterEqual(len(b.trades), 1)
        self.assertAlmostEqual(a.trades[0].shares, b.trades[0].shares, places=6)

    def test_first_bar_only_sizes_zero(self):
        df = _daily_ohlcv(1)
        spec = validate_spec(
            default_spec(
                sizing={"mode": "volatility_target", "value": 20, "atr_period": 14},
                entry={"long": "close > 0"},
                exit={"long": "close < 0"},
            )
        )
        risk = RiskConfig.from_spec(spec, timeframe="1d")
        result = run_backtest(
            df, AlwaysSignal(Signal.BUY.value), initial_capital=100_000, commission=0, slippage=0, risk=risk
        )
        self.assertEqual(len(result.trades), 0)

    def test_intraday_uses_daily_atr_not_bar_atr(self):
        # 20 sessions × 10 one-minute bars. Tiny intraday range, wider daily range.
        rows = []
        start = pd.Timestamp("2024-01-02 09:15:00")
        price = 100.0
        for d in range(20):
            day = start + pd.Timedelta(days=d)
            for m in range(10):
                ts = day + pd.Timedelta(minutes=m)
                # Each day walks high/low by 2.0; each minute range is 0.05
                close = price + d * 0.1
                rows.append(
                    {
                        "date": ts,
                        "open": close,
                        "high": close + 0.05,
                        "low": close - 0.05,
                        "close": close,
                        "volume": 1000,
                    }
                )
            # Force daily range via first/last prints
            rows[-10]["high"] = rows[-10]["close"] + 2.0
            rows[-1]["low"] = rows[-1]["close"] - 2.0
        df = pd.DataFrame(rows)
        daily_vol = daily_instrument_vol_series(df, period=5, timeframe="1m")
        bar_atr = (df["high"] - df["low"]).rolling(5).mean()
        # After warm-up, daily vol should be much larger than 1-minute ATR
        self.assertGreater(float(daily_vol.dropna().iloc[-1]), float(bar_atr.dropna().iloc[-1]) * 5)

        sizer_daily = build_share_sizer("volatility_target", 20, df, atr_period=5, max_leverage=10, timeframe="1m")
        last = len(df) - 1
        shares = sizer_daily(100_000, float(df["close"].iloc[last]), last)
        # If we had used 1-minute ATR, size would explode vs daily vol
        naive = shares_volatility_target(100_000, float(df["close"].iloc[last]), float(bar_atr.iloc[last]), 20, max_leverage=10)
        self.assertGreater(naive.shares, shares * 3)

    def _five_min_session(self, n: int, start="2024-01-02 09:15:00") -> pd.DataFrame:
        dates = pd.date_range(start, periods=n, freq="5min")
        close = [100.0] * n
        return pd.DataFrame(
            {
                "date": dates,
                "open": close,
                "high": [101.0] * n,
                "low": [99.0] * n,
                "close": close,
                "volume": [1000] * n,
            }
        )

    def test_5m_prefix_matches_appended_same_session_both_atr_modes(self):
        prefix = self._five_min_session(1)
        full = self._five_min_session(3)
        for mode, value in (("volatility_target", 20), ("risk_percent", 1.0)):
            spec = validate_spec(
                default_spec(
                    universe={"symbols": ["BANKNIFTY"], "timeframe": "5m", "market": "IN"},
                    sizing={"mode": mode, "value": value, "atr_period": 1, "atr_stop_mult": 2.0, "max_leverage": 10},
                    entry={"long": "close > 0"},
                    exit={"long": "close < 0"},
                )
            )
            risk_a = RiskConfig.from_spec(spec, timeframe="5m")
            risk_b = RiskConfig.from_spec(spec, timeframe="5m")
            a = run_backtest(prefix, AlwaysSignal(Signal.BUY.value), initial_capital=100_000, commission=0, slippage=0, risk=risk_a)
            b = run_backtest(full, AlwaysSignal(Signal.BUY.value), initial_capital=100_000, commission=0, slippage=0, risk=risk_b)
            shares_a = a.trades[0].shares if a.trades else 0.0
            # First bar of the full series is the same decision as the prefix
            sizer_full = risk_b.share_sizer(full)
            shares_full_first = sizer_full(100_000, 100.0, 0)
            self.assertAlmostEqual(shares_a, shares_full_first, places=6)
            # Incomplete first session has no prior daily ATR, so the prefix must not open
            # a trade that disappears once later same-session bars arrive.
            self.assertEqual(shares_a, 0.0)
            self.assertEqual(len(a.trades), 0)
            self.assertEqual(len(b.trades), 0)


class TestDSLAndEngine(unittest.TestCase):
    def test_dsl_allows_volatility_target(self):
        spec = validate_spec(
            default_spec(
                sizing={
                    "mode": "volatility_target",
                    "value": 20,
                    "atr_period": 14,
                    "max_leverage": 1.0,
                }
            )
        )
        risk = RiskConfig.from_spec(spec)
        self.assertEqual(risk.sizing_mode, "volatility_target")
        self.assertAlmostEqual(risk.target_annual_vol, 0.20, places=6)

    def test_target_annual_vol_overrides_value(self):
        spec = validate_spec(
            default_spec(
                sizing={"mode": "volatility_target", "value": 10, "target_annual_vol": 0.25},
            )
        )
        risk = RiskConfig.from_spec(spec, timeframe="1d")
        self.assertAlmostEqual(risk.target_annual_vol, 0.25, places=6)
        df = _daily_ohlcv(40)
        sizer = risk.share_sizer(df)
        shares_25 = sizer(100_000, 100.0, 20)
        spec20 = validate_spec(default_spec(sizing={"mode": "volatility_target", "value": 20}))
        shares_20 = RiskConfig.from_spec(spec20, timeframe="1d").share_sizer(df)(100_000, 100.0, 20)
        self.assertAlmostEqual(shares_25 / shares_20, 0.25 / 0.20, places=5)

    def test_dsl_rejects_bad_mode(self):
        with self.assertRaises(DSLValidationError):
            validate_spec(default_spec(sizing={"mode": "kelly", "value": 1}))

    def test_engine_vol_target_runs(self):
        df = load_sample_data()
        if len(df) < 30:
            self.skipTest("sample too short")
        spec = validate_spec(
            default_spec(
                name="VolTarget RSI",
                sizing={"mode": "volatility_target", "value": 15, "atr_period": 14},
                constraints={"allow_short": False, "stop_loss_pct": 3.0},
            )
        )
        risk = RiskConfig.from_spec(spec, timeframe="1d")
        result = run_backtest(df, DSLStrategy(spec=spec), risk=risk)
        self.assertTrue(result.strategy_params["risk"]["dynamic_sizing"])
        self.assertIsNotNone(result.final_value)

    def test_engine_risk_percent_runs(self):
        df = load_sample_data()
        spec = validate_spec(
            default_spec(
                sizing={"mode": "risk_percent", "value": 1.0, "atr_stop_mult": 2.0},
                constraints={"allow_short": False, "stop_loss_pct": 2.0},
            )
        )
        risk = RiskConfig.from_spec(spec, timeframe="1d")
        result = run_backtest(df, DSLStrategy(spec=spec), risk=risk)
        self.assertTrue(result.strategy_params["risk"]["dynamic_sizing"])

    def test_preview_matches_engine_share_count(self):
        df = _daily_ohlcv(40, close=100.0, half_range=1.0)
        spec = validate_spec(
            default_spec(
                sizing={"mode": "volatility_target", "value": 20, "atr_period": 14, "max_leverage": 1.0},
            )
        )
        risk = RiskConfig.from_spec(spec, timeframe="1d")
        bar = 20
        engine_shares = risk.share_sizer(df)(100_000, 100.0, bar)
        atr = float(daily_instrument_vol_series(df, 14, timeframe="1d").iloc[bar])
        preview = preview_sizing(
            mode="volatility_target",
            equity=100_000,
            price=100.0,
            value=20,
            atr=atr,
            max_leverage=1.0,
        )
        self.assertAlmostEqual(engine_shares, preview.shares, places=6)


class TestStopsBacktestAndPaper(unittest.TestCase):
    def setUp(self):
        init_db()
        self.db = get_session()
        self.user = register_user(self.db, f"stop{id(self)}@example.com", "secret12")

    def tearDown(self):
        self.db.close()

    def _crash_frame(self) -> pd.DataFrame:
        # 16 identical bars so ATR(14) is ready, then 100 → 98 → 90
        closes = [100.0] * 16 + [100.0, 98.0, 90.0]
        df = _daily_ohlcv(len(closes), close=100.0, half_range=0.5)
        return _with_closes(df, closes, half_range=0.5)

    def test_atr_stop_limits_loss_in_backtest(self):
        df = self._crash_frame()
        spec = validate_spec(
            default_spec(
                sizing={"mode": "risk_percent", "value": 1.0, "atr_period": 14, "atr_stop_mult": 2.0, "max_leverage": 10},
                constraints={"allow_short": False},
            )
        )
        risk = RiskConfig.from_spec(spec, timeframe="1d")
        result = run_backtest(
            df, SignalAt(15), initial_capital=100_000, commission=0, slippage=0, risk=risk
        )
        self.assertGreaterEqual(len(result.trades), 1)
        loss = 100_000 - result.final_value
        # Risk budget is 1% = 1000; without a stop the 100→90 path loses ~5k on 500 shares
        self.assertLess(loss, 1500.0)
        self.assertGreater(loss, 500.0)
        self.assertEqual(len(result.trades), 1)

    def test_atr_stop_matches_paper(self):
        df = self._crash_frame()
        spec = validate_spec(
            default_spec(
                sizing={"mode": "risk_percent", "value": 1.0, "atr_period": 14, "atr_stop_mult": 2.0, "max_leverage": 10},
                constraints={"allow_short": False},
                indicators=[{"id": "sma", "type": "sma", "params": {"period": 14}}],
                entry={"long": "sma > 0"},
                exit={"long": "sma < 0"},
            )
        )
        risk = RiskConfig.from_spec(spec, timeframe="1d")
        bt = run_backtest(df, DSLStrategy(spec=spec), initial_capital=100_000, commission=0, slippage=0, risk=risk)
        self.assertGreaterEqual(len(bt.trades), 1)
        self.assertGreater(bt.trades[0].shares, 0.0)
        session = start_paper_session(
            self.db, self.user.id, df, spec, initial_capital=100_000, commission=0, slippage=0,
            market_meta={"resolved_source": "csv", "dataset_timeframe": "1d"},
        )
        # Step through so a stop can fire on a later bar than the entry
        step_paper_session(self.db, session, df, bars=16, exhaust_completes=False)
        self.db.refresh(session)
        mid = json.loads(session.fills_json or "[]")
        self.assertTrue(any(f.get("action") == "BUY" for f in mid), mid)
        self.assertIsNotNone(json.loads(session.position_json or "null"))
        self.assertGreater(float(json.loads(session.position_json)["shares"]), 0.0)
        payload = step_paper_session(self.db, session, df, bars=len(df), exhaust_completes=True)
        actions = [f.get("action") for f in payload["fills"]]
        self.assertIn("BUY", actions)
        self.assertIn("STOP", actions)
        self.assertIsNone(payload["position"])
        self.assertAlmostEqual(bt.final_value, float(payload["equity"]), places=4)
        self.assertLess(100_000 - float(payload["equity"]), 1500.0)
        self.assertGreater(100_000 - float(payload["equity"]), 0.0)

    def test_explicit_stop_matches_backtest_and_paper(self):
        df = self._crash_frame()
        spec = validate_spec(
            default_spec(
                sizing={"mode": "risk_percent", "value": 1.0, "atr_period": 14, "max_leverage": 10},
                constraints={"allow_short": False, "stop_loss_pct": 2.0},
                indicators=[{"id": "sma", "type": "sma", "params": {"period": 14}}],
                entry={"long": "sma > 0"},
                exit={"long": "sma < 0"},
            )
        )
        risk = RiskConfig.from_spec(spec)
        bt = run_backtest(
            df, DSLStrategy(spec=spec), initial_capital=100_000, commission=0, slippage=0, risk=risk
        )
        self.assertGreaterEqual(len(bt.trades), 1)
        bt_loss = 100_000 - bt.final_value
        self.assertGreater(bt_loss, 0.0)

        session = start_paper_session(
            self.db, self.user.id, df, spec, initial_capital=100_000, commission=0, slippage=0
        )
        # Two-step replay: enter, then stop on the next step; ledger must record STOP
        step_paper_session(self.db, session, df, bars=17, exhaust_completes=False)
        self.db.refresh(session)
        mid_fills = json.loads(session.fills_json or "[]")
        self.assertTrue(any(f.get("action") == "BUY" for f in mid_fills), mid_fills)
        self.assertIsNotNone(json.loads(session.position_json or "null"))
        payload = step_paper_session(self.db, session, df, bars=1, exhaust_completes=False)
        actions = [f.get("action") for f in payload["fills"]]
        self.assertIn("BUY", actions)
        self.assertIn("STOP", actions)
        self.assertIsNone(payload["position"])
        paper_loss = 100_000 - float(payload["equity"])
        self.assertAlmostEqual(bt_loss, paper_loss, places=4)
        self.assertLess(paper_loss, 1500.0)

    def test_paper_does_not_log_buy_when_size_is_zero(self):
        df = _daily_ohlcv(3)
        spec = validate_spec(
            default_spec(
                sizing={"mode": "volatility_target", "value": 20, "atr_period": 14},
                entry={"long": "close > 0"},
                exit={"long": "close < 0"},
            )
        )
        session = start_paper_session(
            self.db, self.user.id, df, spec, initial_capital=100_000, commission=0, slippage=0,
            market_meta={"resolved_source": "csv", "dataset_timeframe": "1d"},
        )
        payload = step_paper_session(self.db, session, df, bars=3)
        buys = [f for f in payload["fills"] if f.get("action") == "BUY"]
        self.assertEqual(buys, [])
        self.assertIsNone(payload["position"])


class TestExecutionCostsAndShorts(unittest.TestCase):
    def test_half_spread_changes_fills(self):
        df = _daily_ohlcv(5, close=100.0, half_range=0.0)
        cheap = run_backtest(
            df, AlwaysSignal(Signal.BUY.value), initial_capital=100_000, commission=0, slippage=0, half_spread=0.0
        )
        wide = run_backtest(
            df, AlwaysSignal(Signal.BUY.value), initial_capital=100_000, commission=0, slippage=0, half_spread=0.01
        )
        self.assertGreater(cheap.final_value, wide.final_value)

    def test_short_cover_commission_on_cover_notional(self):
        engine = BacktestEngine(
            initial_capital=100_000,
            commission=0.01,
            slippage=0.0,
            half_spread=0.0,
            allow_short=True,
            share_sizer=lambda equity, price, i: 10.0,
        )
        day = datetime(2024, 1, 2)
        self.assertTrue(engine._open_position(day, 100.0, "SHORT"))
        # Sale 1000, commission 10 → cash 100_990
        self.assertAlmostEqual(engine.cash, 100_990.0, places=6)
        engine._close_position(day, 150.0)
        # Cover 1500 + commission 15; reviewer: 15 due not 5
        self.assertAlmostEqual(engine.cash, 100_990.0 - 1500.0 - 15.0, places=6)
        self.assertAlmostEqual(engine.trades[0].pnl, -500.0, places=6)

    def test_long_round_trip_ledger(self):
        engine = BacktestEngine(
            initial_capital=100_000,
            commission=0.01,
            slippage=0.0,
            share_sizer=lambda equity, price, i: 10.0,
        )
        day = datetime(2024, 1, 2)
        engine._open_position(day, 100.0, "LONG")
        self.assertAlmostEqual(engine.cash, 100_000.0 - 1000.0 - 10.0, places=6)
        engine._close_position(day, 110.0)
        self.assertAlmostEqual(engine.cash, 98_990.0 + 1100.0 - 11.0, places=6)


class TestPaperHalfSpread(unittest.TestCase):
    def setUp(self):
        init_db()
        self.db = get_session()
        self.user = register_user(self.db, f"spread{id(self)}@example.com", "secret12")

    def tearDown(self):
        self.db.close()

    def test_spec_half_spread_applies_in_paper_and_backtest(self):
        df = _daily_ohlcv(4, close=100.0, half_range=0.0)
        spec = validate_spec(
            default_spec(
                sizing={"mode": "fixed_shares", "value": 10, "half_spread": 0.01},
                entry={"long": "close > 0"},
                exit={"long": "close < 0"},
            )
        )
        risk = RiskConfig.from_spec(spec)
        bt = run_backtest(
            df,
            DSLStrategy(spec=spec),
            initial_capital=100_000,
            commission=0,
            slippage=0,
            risk=risk,
        )
        session = start_paper_session(
            self.db, self.user.id, df, spec, initial_capital=100_000, commission=0, slippage=0
        )
        payload = step_paper_session(self.db, session, df, bars=len(df))
        self.assertAlmostEqual(bt.final_value, 99_980.0, places=4)
        self.assertAlmostEqual(float(payload["equity"]), bt.final_value, places=4)
        self.assertAlmostEqual(float(payload["equity"]), 99_980.0, places=4)


class TestRequestTimeframeOverride(unittest.TestCase):
    """Flask path: request timeframe must drive sizing, not only the Spec label."""

    def setUp(self):
        from src.api_server import app

        init_db()
        self.client = app.test_client()
        reg = self.client.post(
            "/api/auth/register",
            json={"email": f"tf{id(self)}@example.com", "password": "secret12"},
        )
        self.assertEqual(reg.status_code, 200, reg.get_json())
        self.token = reg.get_json()["token"]
        self.headers = {"Authorization": f"Bearer {self.token}"}

    def _five_min_first_session(self) -> pd.DataFrame:
        dates = pd.date_range("2024-01-02 09:15:00", periods=3, freq="5min")
        close = [100.0, 100.0, 100.0]
        return pd.DataFrame(
            {
                "date": dates,
                "open": close,
                "high": [101.0, 101.0, 101.0],
                "low": [99.0, 99.0, 99.0],
                "close": close,
                "volume": [1000, 1000, 1000],
            }
        )

    def _spec(self, mode: str, value: float) -> dict:
        return default_spec(
            universe={"symbols": ["BANKNIFTY"], "timeframe": "1d", "market": "IN"},
            sizing={
                "mode": mode,
                "value": value,
                "atr_period": 1,
                "atr_stop_mult": 2.0,
                "max_leverage": 10,
            },
            entry={"long": "close > 0"},
            exit={"long": "close < 0"},
        )

    def _fake_load(self, req: MarketDataRequest):
        df = self._five_min_first_session()
        meta = {
            **req.to_meta(),
            "resolved_source": "live",
            "resolved_provider": "mock",
            "bars": len(df),
        }
        return df, meta

    def test_request_5m_override_blocks_first_session_trades(self):
        from unittest.mock import patch

        for mode, value in (("volatility_target", 20), ("risk_percent", 1.0)):
            spec = self._spec(mode, value)
            payload = {
                "spec": spec,
                "timeframe": "5m",
                "data_source": "live",
                "provider": "yahoo",
                "symbol": "BANKNIFTY",
                "initial_capital": 100_000,
                "commission": 0,
                "slippage": 0,
            }
            with patch("src.platform.routes.load_market_frame", side_effect=self._fake_load):
                bt = self.client.post("/api/backtest/dsl", json=payload)
                self.assertEqual(bt.status_code, 200, bt.get_json())
                body = bt.get_json()
                self.assertEqual(body.get("market_data", {}).get("timeframe"), "5m")
                self.assertEqual(body.get("trades") or [], [])

                started = self.client.post("/api/paper/start", json=payload, headers=self.headers)
                self.assertEqual(started.status_code, 200, started.get_json())
                session_id = started.get_json()["session"]["id"]
                stepped = self.client.post(
                    f"/api/paper/{session_id}/step",
                    json={"bars": 3},
                    headers=self.headers,
                )
                self.assertEqual(stepped.status_code, 200, stepped.get_json())
                fills = stepped.get_json()["session"]["fills"]
                buys = [f for f in fills if f.get("action") == "BUY"]
                self.assertEqual(buys, [])
                self.assertIsNone(stepped.get_json()["session"]["position"])

    def test_csv_requires_explicit_timeframe_not_spec_label(self):
        from unittest.mock import patch

        spec = self._spec("volatility_target", 20)

        def fake_csv(req: MarketDataRequest):
            df = self._five_min_first_session()
            meta = {
                **req.to_meta(),
                "resolved_source": "csv",
                "resolved_provider": "csv",
                "bars": len(df),
            }
            return df, meta

        with patch("src.platform.routes.load_market_frame", side_effect=fake_csv):
            missing = self.client.post(
                "/api/backtest/dsl",
                json={
                    "spec": spec,
                    "data_source": "csv",
                    "initial_capital": 100_000,
                    "commission": 0,
                    "slippage": 0,
                },
            )
            explicit = self.client.post(
                "/api/backtest/dsl",
                json={
                    "spec": spec,
                    "data_source": "csv",
                    "timeframe": "5m",
                    "initial_capital": 100_000,
                    "commission": 0,
                    "slippage": 0,
                },
            )
        self.assertEqual(missing.status_code, 400, missing.get_json())
        self.assertIn("explicit timeframe", (missing.get_json() or {}).get("error", ""))
        self.assertEqual(explicit.status_code, 200, explicit.get_json())
        self.assertEqual(explicit.get_json().get("trades") or [], [])


class TestCausalPrefixDecisions(unittest.TestCase):
    """Truncate vs extended data must not change decisions on the common prefix."""

    def setUp(self):
        from src.api_server import app

        init_db()
        self.db = get_session()
        self.user = register_user(self.db, f"causal{id(self)}@example.com", "secret12")
        self.client = app.test_client()

    def tearDown(self):
        self.db.close()

    def _intraday_two_sessions(self) -> pd.DataFrame:
        rows = []
        for day, start in (("2024-01-02", "09:15:00"), ("2024-01-03", "09:15:00")):
            stamps = pd.date_range(f"{day} {start}", periods=4, freq="5min")
            for ts in stamps:
                rows.append(
                    {
                        "date": ts,
                        "open": 100.0,
                        "high": 101.0,
                        "low": 99.0,
                        "close": 100.0,
                        "volume": 1000,
                    }
                )
        return pd.DataFrame(rows)

    def _spec(self, mode: str, value: float, timeframe: str = "1d", *, delayed_entry: bool = True) -> dict:
        indicators = [{"id": "sma", "type": "sma", "params": {"period": 5}}] if delayed_entry else []
        entry = "sma > 0" if delayed_entry else "close > 0"
        exit_ = "sma < 0" if delayed_entry else "close < 0"
        return validate_spec(
            default_spec(
                universe={"symbols": ["BANKNIFTY"], "timeframe": timeframe, "market": "IN"},
                sizing={
                    "mode": mode,
                    "value": value,
                    "atr_period": 1,
                    "atr_stop_mult": 2.0,
                    "max_leverage": 10,
                    "half_spread": 0.001,
                },
                indicators=indicators,
                entry={"long": entry},
                exit={"long": exit_},
            )
        )

    def _cadence_meta(self, source: str, timeframe: str) -> dict:
        meta = {"resolved_source": source, "timeframe": timeframe}
        if source == "csv":
            meta["dataset_timeframe"] = timeframe
        else:
            meta["explicit_timeframe"] = timeframe
        return meta

    def _bind(self, spec, df, source: str, timeframe: str):
        risk = RiskConfig.from_spec(spec)
        risk.bind_frame_cadence(
            df,
            spec=spec,
            meta=self._cadence_meta(source, timeframe),
            request_timeframe=timeframe,
        )
        return risk

    def _decision_trace(self, df, spec, source, timeframe):
        risk = self._bind(spec, df, source, timeframe)
        sizer = risk.share_sizer(df)
        stop_fn = risk.stop_distance_fn(df)
        rows = []
        for i in range(len(df)):
            price = float(df["close"].iloc[i])
            shares = 0.0 if sizer is None else round(float(sizer(100_000, price, i)), 6)
            stop = None if stop_fn is None else stop_fn(price, i)
            stop_r = None if stop is None else round(float(stop), 6)
            rows.append((str(df["date"].iloc[i]), shares, stop_r))
        return rows

    def _backtest_entries(self, df, spec, source, timeframe):
        risk = self._bind(spec, df, source, timeframe)
        result = run_backtest(
            df,
            DSLStrategy(spec=spec),
            initial_capital=100_000,
            commission=0.001,
            slippage=0.0005,
            risk=risk,
        )
        return [
            (str(pd.Timestamp(t.entry_date)), round(float(t.shares), 6), round(float(t.entry_price), 6))
            for t in result.trades
        ]

    def _paper_prefix(self, df, spec, source, timeframe, bars: int):
        session = start_paper_session(
            self.db,
            self.user.id,
            df,
            spec,
            initial_capital=100_000,
            commission=0.001,
            slippage=0.0005,
            market_meta=self._cadence_meta(source, timeframe),
        )
        payload = step_paper_session(self.db, session, df, bars=bars, exhaust_completes=False)
        fills = [
            (f.get("action"), f.get("bar_index"), round(float((f.get("position") or {}).get("shares") or 0.0), 6))
            for f in payload["fills"]
            if f.get("action") != "EOD_FLAT"
        ]
        pos = payload["position"]
        shares = round(float(pos["shares"]), 6) if pos else 0.0
        return fills, shares, float(payload["cash"])

    def _assert_prefix_stable(self, full, spec, mode, source, timeframe, cuts):
        full_trace = self._decision_trace(full, spec, source, timeframe)
        full_entries = self._backtest_entries(full, spec, source, timeframe)
        self.assertTrue(full_entries, msg=f"{mode} {source} never entered")
        paper_opened = False
        for cut in cuts:
            prefix = full.iloc[:cut].reset_index(drop=True)
            prefix_trace = self._decision_trace(prefix, spec, source, timeframe)
            self.assertEqual(
                prefix_trace,
                full_trace[:cut],
                msg=f"size/stop {mode} {source} cut={cut}",
            )
            prefix_entries = self._backtest_entries(prefix, spec, source, timeframe)
            prefix_dates = {str(pd.Timestamp(d)) for d in prefix["date"]}
            extended_on_prefix = [e for e in full_entries if str(pd.Timestamp(e[0])) in prefix_dates]
            self.assertEqual(
                prefix_entries,
                extended_on_prefix,
                msg=f"{mode} {source} cut={cut}",
            )

            paper_fills, paper_shares, paper_cash = self._paper_prefix(
                prefix, spec, source, timeframe, bars=cut
            )
            if any(fill[0] == "BUY" for fill in paper_fills):
                paper_opened = True
            session_full = start_paper_session(
                self.db,
                self.user.id,
                full,
                spec,
                initial_capital=100_000,
                commission=0.001,
                slippage=0.0005,
                market_meta=self._cadence_meta(source, timeframe),
            )
            stepped = step_paper_session(
                self.db, session_full, full, bars=cut, exhaust_completes=False
            )
            full_fills = [
                (f.get("action"), f.get("bar_index"), round(float((f.get("position") or {}).get("shares") or 0.0), 6))
                for f in stepped["fills"]
                if f.get("action") != "EOD_FLAT"
            ]
            self.assertEqual(paper_fills, full_fills, msg=f"paper {mode} {source} cut={cut}")
            full_pos = stepped["position"]
            full_shares = round(float(full_pos["shares"]), 6) if full_pos else 0.0
            self.assertEqual(paper_shares, full_shares)
            self.assertAlmostEqual(paper_cash, float(stepped["cash"]), places=6)
        self.assertTrue(paper_opened, msg=f"paper {mode} {source} never opened")

    def test_prefix_matches_extended_backtest_and_paper(self):
        intraday = self._intraday_two_sessions()
        daily = _daily_ohlcv(8, close=100.0, half_range=1.0)
        # Include the one-bar CSV window that previously flipped cadence.
        for mode, value in (("volatility_target", 20), ("risk_percent", 1.0)):
            for source, timeframe in (("live", "5m"), ("csv", "5m")):
                spec = self._spec(mode, value, timeframe="1d")
                self._assert_prefix_stable(intraday, spec, mode, source, timeframe, (1, 3, 4, 5, 8))
            for source, timeframe in (("live", "1d"), ("csv", "1d")):
                spec = self._spec(mode, value, timeframe="1d")
                self._assert_prefix_stable(daily, spec, mode, source, timeframe, (1, 2, 4, 6))

    def test_csv_end_window_does_not_erase_first_bar_decision(self):
        from unittest.mock import patch

        full = self._intraday_two_sessions().iloc[:3].reset_index(drop=True)
        for mode, value in (("volatility_target", 20), ("risk_percent", 1.0)):
            # Bar-0 entry so a one-bar daily fallback would actually fill.
            spec = self._spec(mode, value, delayed_entry=False)
            decisions = []
            finals = []
            with patch("src.api_server.get_data", return_value=full), patch(
                "src.api_server.get_dataset_timeframe", return_value="5m"
            ):
                for end in ("2024-01-02 09:15:00", "2024-01-02 09:25:00"):
                    resp = self.client.post(
                        "/api/backtest/dsl",
                        json={
                            "spec": spec,
                            "data_source": "csv",
                            "symbol": "BANKNIFTY",
                            "timeframe": "5m",
                            "end": end,
                            "initial_capital": 100_000,
                            "commission": 0.001,
                            "slippage": 0.0005,
                        },
                    )
                    self.assertEqual(resp.status_code, 200, resp.get_json())
                    body = resp.get_json()
                    self.assertEqual(body.get("market_data", {}).get("resolved_source"), "csv")
                    trades = body.get("trades") or []
                    first = [
                        t
                        for t in trades
                        if str(t.get("entry_date", "")).startswith("2024-01-02 09:15:00")
                    ]
                    decisions.append(
                        [(t.get("entry_date"), t.get("entry_price"), t.get("pnl")) for t in first]
                    )
                    finals.append(round(float(body.get("summary", {}).get("final_value") or body.get("final_value") or 0.0), 2))
            self.assertEqual(decisions[0], decisions[1], msg=mode)
            self.assertEqual(decisions[0], [])
            self.assertEqual(finals[0], finals[1], msg=mode)


class TestExplicitCadenceRegressions(unittest.TestCase):
    def setUp(self):
        from src.api_server import app

        init_db()
        self.db = get_session()
        self.user = register_user(self.db, f"cadence{id(self)}@example.com", "secret12")
        self.client = app.test_client()
        reg = self.client.post(
            "/api/auth/register",
            json={"email": f"cadenceapi{id(self)}@example.com", "password": "secret12"},
        )
        self.token = reg.get_json()["token"]
        self.headers = {"Authorization": f"Bearer {self.token}"}

    def tearDown(self):
        self.db.close()

    def _weekend_gap(self) -> pd.DataFrame:
        # Friday 09:15 / 09:20 then Monday 09:15. Median spacing looks daily;
        # explicit 5m must size Monday from Friday's completed range, not Monday TR.
        rows = [
            {"date": "2024-01-05 09:15:00", "open": 100.0, "high": 102.0, "low": 98.0, "close": 100.0, "volume": 1000},
            {"date": "2024-01-05 09:20:00", "open": 100.0, "high": 102.0, "low": 98.0, "close": 100.0, "volume": 1000},
            {"date": "2024-01-08 09:15:00", "open": 100.0, "high": 111.0, "low": 100.0, "close": 100.0, "volume": 1000},
        ]
        return pd.DataFrame(rows)

    def _spec(self, mode: str, value: float) -> dict:
        return validate_spec(
            default_spec(
                universe={"symbols": ["BANKNIFTY"], "timeframe": "1d", "market": "IN"},
                sizing={
                    "mode": mode,
                    "value": value,
                    "atr_period": 1,
                    "atr_stop_mult": 2.0,
                    "max_leverage": 10,
                },
                indicators=[{"id": "sma", "type": "sma", "params": {"period": 3}}],
                entry={"long": "sma > 0"},
                exit={"long": "sma < 0"},
            )
        )

    def test_weekend_gap_uses_explicit_intraday_not_median_spacing(self):
        df = self._weekend_gap()
        friday_range = 4.0
        monday_range = 11.0
        vol_5m = daily_instrument_vol_series(df, period=1, timeframe="5m")
        vol_1d = daily_instrument_vol_series(df, period=1, timeframe="1d")
        self.assertAlmostEqual(float(vol_5m.iloc[-1]), friday_range, places=6)
        self.assertAlmostEqual(float(vol_1d.iloc[-1]), monday_range, places=6)

        for mode, value in (("volatility_target", 20), ("risk_percent", 1.0)):
            spec = self._spec(mode, value)
            risk = RiskConfig.from_spec(spec)
            risk.bind_frame_cadence(
                df,
                spec=spec,
                meta={"resolved_source": "csv", "dataset_timeframe": "5m"},
                request_timeframe="5m",
            )
            shares = risk.share_sizer(df)(100_000, 100.0, len(df) - 1)
            if mode == "volatility_target":
                expected = shares_volatility_target(
                    100_000, 100.0, friday_range, 20, max_leverage=10
                ).shares
                wrong = shares_volatility_target(
                    100_000, 100.0, monday_range, 20, max_leverage=10
                ).shares
            else:
                expected = shares_risk_percent(
                    100_000, 100.0, 1.0, friday_range * 2.0, max_leverage=10
                ).shares
                wrong = shares_risk_percent(
                    100_000, 100.0, 1.0, monday_range * 2.0, max_leverage=10
                ).shares
            self.assertAlmostEqual(shares, expected, places=5, msg=mode)
            self.assertNotAlmostEqual(shares, wrong, places=2, msg=mode)

            session = start_paper_session(
                self.db,
                self.user.id,
                df,
                spec,
                initial_capital=100_000,
                commission=0,
                slippage=0,
                market_meta={"resolved_source": "csv", "dataset_timeframe": "5m", "explicit_timeframe": "5m"},
            )
            payload = step_paper_session(self.db, session, df, bars=len(df), exhaust_completes=False)
            pos = payload["position"]
            self.assertIsNotNone(pos, msg=mode)
            self.assertAlmostEqual(float(pos["shares"]), expected, places=4, msg=mode)

    def test_preview_csv_timeframe_is_not_treated_as_live(self):
        from unittest.mock import patch

        five_min = self._weekend_gap()
        payload = {
            "mode": "volatility_target",
            "equity": 100_000,
            "value": 20,
            "atr_period": 1,
            "max_leverage": 10,
            "data_source": "csv",
            "timeframe": "1d",
        }

        def fake_csv(req: MarketDataRequest):
            return five_min, {
                **req.to_meta(),
                "resolved_source": "csv",
                "resolved_provider": "csv",
                "dataset_timeframe": "5m",
                "bars": len(five_min),
            }

        with patch("src.platform.routes.load_market_frame", side_effect=fake_csv):
            preview = self.client.post("/api/research/sizing-preview", json=payload)
            backtest = self.client.post(
                "/api/backtest/dsl",
                json={
                    "spec": self._spec("volatility_target", 20),
                    "data_source": "csv",
                    "timeframe": "1d",
                    "initial_capital": 100_000,
                },
            )
        self.assertEqual(preview.status_code, 400, preview.get_json())
        self.assertIn("inconsistent", (preview.get_json() or {}).get("error", ""))
        self.assertEqual(backtest.status_code, 400, backtest.get_json())
        self.assertIn("inconsistent", (backtest.get_json() or {}).get("error", ""))

        missing = dict(payload)
        missing.pop("timeframe")

        def fake_csv_no_store(req: MarketDataRequest):
            return five_min, {
                **req.to_meta(),
                "resolved_source": "csv",
                "resolved_provider": "csv",
                "bars": len(five_min),
            }

        with patch("src.platform.routes.load_market_frame", side_effect=fake_csv_no_store):
            rejected = self.client.post("/api/research/sizing-preview", json=missing)
        self.assertEqual(rejected.status_code, 400, rejected.get_json())
        self.assertIn("explicit timeframe", (rejected.get_json() or {}).get("error", ""))


class TestLiveSizingAndCoarseBars(unittest.TestCase):
    def setUp(self):
        from src.api_server import app

        init_db()
        self.db = get_session()
        self.email = f"livecadence{id(self)}@example.com"
        self.user = register_user(self.db, self.email, "secret12")
        self.client = app.test_client()
        login = self.client.post(
            "/api/auth/login",
            json={"email": self.email, "password": "secret12"},
        )
        self.headers = {"Authorization": f"Bearer {login.get_json()['token']}"}
        os.environ["BROKER_LIVE_ENABLED"] = "1"
        os.environ["KITE_API_KEY"] = "key"
        os.environ["KITE_ACCESS_TOKEN"] = "token"
        os.environ["BROKER_LIVE_ALLOWED_USERS"] = str(self.user.id)

    def tearDown(self):
        self.db.close()
        os.environ.pop("BROKER_LIVE_ENABLED", None)
        os.environ.pop("BROKER_LIVE_ALLOWED_USERS", None)
        os.environ.pop("KITE_API_KEY", None)
        os.environ.pop("KITE_ACCESS_TOKEN", None)

    def _live_payload(self, sizing: dict) -> dict:
        spec = validate_spec(
            default_spec(
                sizing=sizing,
                entry={"long": "close > 0"},
                exit={"long": "close < 0"},
            )
        )
        return {
            "spec": spec,
            "execution_mode": "live",
            "confirm_live": True,
            "data_source": "live",
            "provider": "yahoo",
            "symbol": "RELIANCE",
            "timeframe": "1d",
        }

    def test_live_rejects_dynamic_sizing_and_atr_stops(self):
        from unittest.mock import patch

        limits = {"order_notional": 100000, "daily_orders": 10, "drawdown": 0.1, "max_symbols": 2}
        saved = self.client.put("/api/risk/limits", headers=self.headers, json={"version": 0, "limits": limits})
        self.assertEqual(saved.status_code, 200, saved.get_json())
        self.enterContext(patch("src.platform.routes.require_session_storage"))
        self.enterContext(patch("src.platform.paper.require_session_storage"))
        cases = (
            {"mode": "volatility_target", "value": 20, "atr_period": 14, "max_leverage": 2},
            {"mode": "risk_percent", "value": 1.0, "atr_period": 14, "atr_stop_mult": 2.0, "max_leverage": 2},
            {"mode": "fixed_shares", "value": 2000, "max_leverage": 2},
        )
        df = _daily_ohlcv(8)

        def fake_live(req: MarketDataRequest):
            return df, {
                **req.to_meta(),
                "resolved_source": "live",
                "resolved_provider": "yahoo",
                "bars": len(df),
            }

        with patch("src.platform.routes.load_market_frame", side_effect=fake_live):
            for sizing in cases:
                resp = self.client.post(
                    "/api/paper/start",
                    headers=self.headers,
                    json=self._live_payload(sizing),
                )
                self.assertEqual(resp.status_code, 400, resp.get_json())
                error = (resp.get_json() or {}).get("error", "")
                self.assertIn("percent_equity", error)
                self.assertIn("live", error.lower())

            allowed = self.client.post(
                "/api/paper/start",
                headers=self.headers,
                json=self._live_payload({"mode": "percent_equity", "value": 95}),
            )
        self.assertEqual(allowed.status_code, 200, allowed.get_json())

    def test_weekly_and_monthly_bars_rejected_for_daily_atr(self):
        from unittest.mock import patch

        from src.platform.sizing import CadenceError, daily_instrument_vol_series

        weekly = _daily_ohlcv(8, half_range=8.0)
        for label in ("1w", "1mo"):
            with self.assertRaises(CadenceError) as raised:
                daily_instrument_vol_series(weekly, period=1, timeframe=label)
            self.assertIn("coarser than daily", str(raised.exception))

        spec = validate_spec(
            default_spec(
                sizing={"mode": "volatility_target", "value": 20, "atr_period": 1, "max_leverage": 10},
                entry={"long": "close > 0"},
                exit={"long": "close < 0"},
            )
        )

        def fake_frame(req: MarketDataRequest):
            return weekly, {
                **req.to_meta(),
                "resolved_source": "csv",
                "resolved_provider": "csv",
                "dataset_timeframe": req.timeframe,
                "bars": len(weekly),
            }

        with patch("src.platform.routes.load_market_frame", side_effect=fake_frame):
            for label in ("1w", "1mo"):
                preview = self.client.post(
                    "/api/research/sizing-preview",
                    json={
                        "mode": "volatility_target",
                        "equity": 100_000,
                        "value": 20,
                        "atr_period": 1,
                        "max_leverage": 10,
                        "data_source": "csv",
                        "timeframe": label,
                    },
                )
                backtest = self.client.post(
                    "/api/backtest/dsl",
                    json={
                        "spec": spec,
                        "data_source": "csv",
                        "timeframe": label,
                        "initial_capital": 100_000,
                    },
                )
                self.assertEqual(preview.status_code, 400, preview.get_json())
                self.assertIn("coarser than daily", (preview.get_json() or {}).get("error", ""))
                self.assertEqual(backtest.status_code, 400, backtest.get_json())
                self.assertIn("coarser than daily", (backtest.get_json() or {}).get("error", ""))


if __name__ == "__main__":
    unittest.main()
