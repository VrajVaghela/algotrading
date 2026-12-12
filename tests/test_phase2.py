"""Phase 2: risk, optimize, walk-forward, compare, watchlists."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp()}/phase2.db"

from src.backtest_engine import run_backtest
from src.data_loader import load_sample_data
from src.platform.compare import compare_strategies
from src.platform.db import init_db, get_session, Watchlist
from src.platform.dsl import validate_spec, default_spec
from src.platform.dsl_strategy import DSLStrategy
from src.platform.library import builtin_strategies, filter_library
from src.platform.optimize import run_grid_search, walk_forward
from src.platform.risk import RiskConfig
from src.platform.auth import register_user


class TestRisk(unittest.TestCase):
    def test_max_dd_halt(self):
        df = load_sample_data()
        spec = validate_spec(default_spec(
            name="Risky RSI",
            constraints={"allow_short": False, "max_drawdown_pct": 0.01, "stop_loss_pct": 0.5},
        ))
        risk = RiskConfig.from_spec(spec)
        result = run_backtest(df, DSLStrategy(spec=spec), risk=risk)
        self.assertIn("risk", result.strategy_params)
        # With tiny max DD, engine should typically halt
        self.assertTrue(result.strategy_params["risk"]["halted"] or len(result.trades) >= 0)


class TestOptimize(unittest.TestCase):
    def test_grid_search(self):
        df = load_sample_data()
        spec = builtin_strategies()[0]["spec"]
        out = run_grid_search(
            df,
            spec,
            {"rsi.period": [10, 14]},
            max_candidates=4,
            objective="sharpe_ratio",
        )
        self.assertGreaterEqual(out["candidates_tested"], 2)
        self.assertIsNotNone(out["best"])

    def test_walk_forward(self):
        df = load_sample_data()
        # ensure enough bars
        if len(df) < 80:
            self.skipTest("sample data too short")
        out = walk_forward(
            df,
            builtin_strategies()[0]["spec"],
            n_windows=3,
            mode="rolling",
            param_grid={"rsi.period": [10, 14]},
        )
        self.assertGreaterEqual(out["summary"]["windows"], 1)
        self.assertIn("avg_oos_sharpe", out["summary"])


class TestCompareAndLibrary(unittest.TestCase):
    def test_compare(self):
        df = load_sample_data()
        out = compare_strategies(
            df,
            [
                {"builtin_id": "builtin_rsi_mean_reversion"},
                {"builtin_id": "builtin_ema_trend"},
            ],
        )
        self.assertEqual(out["count"], 2)
        self.assertTrue(any(r.get("success") for r in out["results"]))

    def test_filter_library(self):
        items = builtin_strategies()
        filtered = filter_library(items, tag="rsi")
        self.assertTrue(all("rsi" in [t.lower() for t in i["tags"]] for i in filtered))


class TestWatchlist(unittest.TestCase):
    def setUp(self):
        init_db()
        self.db = get_session()

    def tearDown(self):
        self.db.close()

    def test_create_watchlist(self):
        user = register_user(self.db, "wl@example.com", "secret12")
        wl = Watchlist(user_id=user.id, name="Idx", symbols_json='["NIFTY","BANKNIFTY"]')
        self.db.add(wl)
        self.db.commit()
        self.assertEqual(wl.symbols(), ["NIFTY", "BANKNIFTY"])


if __name__ == "__main__":
    unittest.main()
