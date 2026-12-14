"""Vol targeting, risk% sizing, and round-trip cost helpers."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp()}/sizing.db"

from src.backtest_engine import run_backtest
from src.data_loader import load_sample_data
from src.platform.costs import estimate_costs, round_trip_cost_bps, round_trip_cost_fraction
from src.platform.dsl import DSLValidationError, validate_spec, default_spec
from src.platform.dsl_strategy import DSLStrategy
from src.platform.risk import RiskConfig
from src.platform.sizing import (
    DAILY_VOL_DIVISOR,
    diversification_multiplier,
    preview_sizing,
    shares_risk_percent,
    shares_volatility_target,
)


class TestSizingMath(unittest.TestCase):
    def test_vol_target_carvers_scalar(self):
        # equity 1e6, 25% annual → daily cash = 1e6*0.25/16
        equity, price, atr = 1_000_000.0, 100.0, 2.0
        out = shares_volatility_target(equity, price, atr, 0.25)
        daily_cash = equity * 0.25 / DAILY_VOL_DIVISOR
        expected_shares = daily_cash / atr  # forecast = 10
        self.assertAlmostEqual(out.shares, expected_shares, places=6)
        self.assertLessEqual(out.equity_fraction, 1.0)

    def test_vol_target_accepts_percent_value(self):
        a = shares_volatility_target(100_000, 50, 1.0, 0.2)
        b = shares_volatility_target(100_000, 50, 1.0, 20)
        self.assertAlmostEqual(a.shares, b.shares, places=6)

    def test_risk_percent_vs_stop(self):
        # 1% of 100k = 1000 risk; stop 2% of price 50 = 1 → 1000 shares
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
        # 0.1% commission + 0.05% slip each side → 0.3% round trip = 30 bps
        self.assertAlmostEqual(round_trip_cost_fraction(0.001, 0.0005), 0.003, places=9)
        self.assertAlmostEqual(round_trip_cost_bps(0.001, 0.0005), 30.0, places=6)

    def test_annual_drag(self):
        est = estimate_costs(commission=0.001, slippage=0.0005, turnover_per_year=10)
        self.assertAlmostEqual(est.annual_drag_fraction, 0.03, places=9)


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
        risk = RiskConfig.from_spec(spec)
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
        risk = RiskConfig.from_spec(spec)
        result = run_backtest(df, DSLStrategy(spec=spec), risk=risk)
        self.assertTrue(result.strategy_params["risk"]["dynamic_sizing"])


if __name__ == "__main__":
    unittest.main()
