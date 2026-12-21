"""Causal simulation: frozen decisions, real position predicates, batch/step parity."""

import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/fills.db")

from causality import assert_prefix_invariant
from src.backtest_engine import run_backtest
from src.indicators import TechnicalIndicators
from src.platform.auth import register_user
from src.platform.db import get_session, init_db, PaperSession
from src.platform.dsl import default_spec, validate_spec
from src.platform.dsl_strategy import DSLStrategy
from src.platform.library import builtin_strategies
from src.platform.nl import compile_natural_language
from src.platform.paper import require_live_fixed_sizing, start_paper_session, step_paper_session
from src.platform.risk import RiskConfig


def bars():
    close = np.array([100., 101., 103., 98., 101., 103., 99., 100.])
    opening = np.array([99., 102., 102., 100., 99., 102., 101., 98.])
    return pd.DataFrame(dict(date=pd.bdate_range("2025-01-01", periods=len(close)),
                             open=opening, close=close, high=np.maximum(opening, close)+1,
                             low=np.minimum(opening, close)-1, volume=100.))


def spec(fill="next_open", short=False, **changes):
    side = "short" if short else "long"
    fields = dict(indicators=[], entry={side: "close <= 100"}, exit={side: "close >= 103"},
                  sizing={"mode": "fixed_shares", "value": 2}, constraints={"allow_short": short})
    if fill:
        fields["execution"] = {"fill": fill}
    return default_spec(**{**fields, **changes})


def batch(df, strategy, slip=0):
    return run_backtest(df, DSLStrategy(spec=strategy), initial_capital=1000, commission=0,
                        slippage=slip, risk=RiskConfig.from_spec(strategy, timeframe="1d"))


class Fills(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        with get_session() as db:
            cls.uid = register_user(db, "s2c@example.com", "password123").id

    def stepped(self, df, strategy):
        with get_session() as db:
            sid = start_paper_session(db, self.uid, df, strategy, initial_capital=1000, commission=0,
                                      slippage=0, market_meta={"dataset_timeframe": "1d"}).id
        history = []
        for i in range(len(df)):
            with get_session() as db:
                view = step_paper_session(db, db.get(PaperSession, sid), df.iloc[:i+1], bars=1,
                                          exhaust_completes=i == len(df)-1)
                history.append({k: view[k] for k in ("cash", "equity", "fills", "position", "pending_intent")})
        return history

    def test_defaults_and_legacy_golden(self):
        self.assertEqual(compile_natural_language("Buy when RSI below 30")["spec"]["execution"]["fill"], "next_open")
        for item in builtin_strategies():
            intraday = item["id"] in ("builtin_buy_on_gap", "builtin_opening_momentum")
            self.assertEqual(item["spec"]["execution"]["fill"], "next_close" if intraday else "next_open")
        self.assertEqual(validate_spec(spec(None, version=2))["execution"]["fill"], "next_open")
        for invalid in ("instant", "same_close"):
            with self.assertRaises(ValueError):
                validate_spec(spec(invalid, version=2))
        with self.assertRaises(ValueError):
            require_live_fixed_sizing(spec("next_close", sizing={"mode": "percent_equity", "value": 50}))
        result = batch(bars().iloc[:3], spec(None))
        self.assertEqual(result.final_value, 1006)
        self.assertEqual(result.trades[0].entry_price, 100)
        self.assertIn("biased", result.strategy_params["warnings"][0])

    def test_batch_stepped_pi_and_restart(self):
        for fill in ("next_open", "next_close"):
            for short in (False, True):
                strategy = spec(fill, short)
                def replay(df):
                    result = batch(df, strategy)
                    stepped = self.stepped(df, strategy)
                    self.assertEqual(result.fills, stepped[-1]["fills"])
                    self.assertEqual(result.pending_intent, stepped[-1]["pending_intent"])
                    self.assertAlmostEqual(result.final_value, stepped[-1]["equity"])
                    np.testing.assert_allclose(result.equity_curve.cash, [x["cash"] for x in stepped])
                    np.testing.assert_allclose(result.equity_curve.equity, [x["equity"] for x in stepped])
                    return stepped
                assert_prefix_invariant(replay, bars(), [1, 2, 3, 5, 7])
                result = batch(bars().iloc[:4], strategy)
                self.assertEqual([f["action"] for f in result.fills],
                                 ["SHORT", "COVER"] if short else ["BUY", "SELL"])
                self.assertEqual(result.trades[0].pnl, (4 if fill == "next_open" else 6) * (1 if short else -1))

    def test_open_impact_and_post_open_information(self):
        for short in (False, True):
            strategy = spec(short=short)
            df = bars().iloc[:4].copy()
            baseline = batch(df, strategy, .01)
            self.assertAlmostEqual(baseline.trades[0].entry_price, 102 * (.99 if short else 1.01))
            self.assertAlmostEqual(baseline.trades[0].exit_price, 100 * (1.01 if short else .99))
            df.loc[1, ["close", "low", "high", "volume"]] = [800, 1, 1000, 0]
            df.loc[1, "tradable"] = False
            df["tradable"] = df.tradable.ne(False)
            self.assertEqual(batch(df, strategy, .01).fills[0], baseline.fills[0])

    def test_decision_quantity_and_atr_stop(self):
        df = bars().iloc[:3].copy()
        strategy = spec(sizing={"mode": "risk_percent", "value": 1, "atr_period": 1, "atr_stop_mult": 1})
        result = batch(df, strategy)
        self.assertAlmostEqual(result.fills[0]["quantity"], 10/3)
        self.assertEqual(result.fills[0]["position"]["stop_price"], 99)
        df.loc[1, ["high", "low"]] = [200, 50]
        self.assertEqual(batch(df, strategy).fills[0], result.fills[0])
        df.loc[1, "open"] = 250
        large = spec(sizing={"mode": "fixed_shares", "value": 20})
        self.assertEqual(batch(df, large).fills[0]["quantity"], 4)
        df.loc[1, "open"] = 50
        self.assertEqual(batch(df, large).fills[0]["quantity"], 10)
        self.assertFalse(batch(df, spec(sizing={"mode": "fixed_shares", "value": 0})).fills)

    def test_stop_from_actual_fill_and_pending_exit(self):
        df = bars().iloc[:3]
        for strategy in (spec(exit={"long": "stop_pct >= 0.9"}),
                         spec(constraints={"stop_loss_pct": .9}),
                         spec(constraints={"max_drawdown_pct": .1})):
            partial = batch(df.iloc[:2], strategy)
            self.assertEqual(partial.pending_intent["action"], "SELL")
            self.assertEqual(len(partial.fills), 1)
            stepped = self.stepped(df, strategy)
            self.assertEqual(stepped[1]["pending_intent"], partial.pending_intent)
            self.assertEqual(stepped[-1]["fills"], batch(df, strategy).fills)
            self.assertIsNone(stepped[-1]["position"])

    def test_no_accidental_short_or_conflicting_entry(self):
        for strategy in (spec(short=True, constraints={"allow_short": False}),
                         spec(entry={"long": "false"}, exit={"long": "true"}, constraints={"allow_short": True}),
                         spec(entry={"long": "true", "short": "true"}, constraints={"allow_short": True})):
            self.assertFalse(batch(bars(), strategy).fills)
        with self.assertRaises(ValueError):
            validate_spec(spec(short=True, constraints={"allow_short": "false"}))
        with self.assertRaises(ValueError):
            validate_spec(spec(short=True, execution={"product": "CNC"}))

    def test_rolling_feed_waits_for_complete_bar_and_does_not_repeat(self):
        df = bars()
        with get_session() as db:
            session = start_paper_session(db, self.uid, df, spec(), initial_capital=1000)
            with patch("src.platform.paper.completed_bar_count", return_value=1):
                first = step_paper_session(db, session, df.iloc[:2], bars=2, exhaust_completes=False)
                self.assertEqual(first["fills"], [])
                self.assertEqual(first["pending_intent"]["action"], "BUY")
            for _ in range(2):
                view = step_paper_session(db, session, df.iloc[1:3], bars=2, exhaust_completes=False)
                self.assertEqual(len(view["fills"]), 1)
                self.assertEqual(view["fills"][0]["date"], str(df.date.iat[1]))
                self.assertEqual(view["pending_intent"]["action"], "SELL")

    def test_short_take_profit_and_no_reentry_after_restart(self):
        for exit_rules, settings in (({"short": "take_pct >= .9"}, {}), ({}, {"take_profit_pct": .9})):
            strategy = spec(short=True, entry={"short": "true"}, exit=exit_rules,
                            constraints={"allow_short": True, **settings})
            result = batch(bars(), strategy)
            self.assertEqual([f["action"] for f in result.fills], ["SHORT", "COVER"])
            self.assertEqual(self.stepped(bars(), strategy)[-1]["fills"], result.fills)
            self.assertIsNone(result.pending_intent)

    def test_api_exposes_fills_and_pending_exit(self):
        from src.api_server import app
        client = app.test_client()
        with patch("src.platform.routes._load_frame_for_request", return_value=(bars().iloc[:3], {})):
            response = client.post("/api/backtest/dsl", json={"spec": spec(short=True)})
            self.assertEqual(response.status_code, 200, response.text)
            data = response.json
            self.assertEqual(data["fill"], "next_open")
            self.assertEqual(data["position"]["side"], "SHORT")
            self.assertEqual(data["pending_intent"]["action"], "COVER")
            self.assertEqual(data["fills"][0]["signal"], -2)
            self.assertEqual(len(data["signals"]["cover"]), 1)
            self.assertEqual(data["warnings"], [])
            legacy = client.post("/api/backtest/dsl", json={"spec": spec(None)})
            self.assertIn("biased", legacy.json["warnings"][0])
            invalid = client.post("/api/backtest/dsl", json={"spec": spec("same_close", version=2)})
            self.assertEqual(invalid.status_code, 400)

    def test_directional_ties_zero_range_and_wilder_smoothing(self):
        high = pd.Series([10., 10., 12., 15., 15.])
        low = pd.Series([10., 10., 8., 7., 6.])
        values = TechnicalIndicators.adx(high, low, (high + low)/2, 2)
        np.testing.assert_allclose(values, [0, 0, 0, 50, 35])
        self.assertTrue(values.between(0, 100).all())
