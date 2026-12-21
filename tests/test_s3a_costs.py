"""Offline India cost fixtures, fill accounting and endpoint parity."""

import os
import tempfile
import unittest

import pandas as pd

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/costs.db")

from causality import assert_prefix_invariant
from src.backtest_engine import run_backtest
from src.platform.analytics.costs_india import IndiaLedger, round_trip_cost, cost_sr_units
from src.platform.auth import register_user
from src.platform.db import get_session, init_db, PaperSession
from src.platform.dsl import default_spec, validate_spec
from src.platform.dsl_strategy import DSLStrategy
from src.platform.paper import require_live_fixed_sizing, start_paper_session, step_paper_session
from src.platform.risk import RiskConfig


def strategy(product="india_cnc", qty=100):
    return default_spec(indicators=[], entry={"long": "close == 100"}, exit={"long": "close > 100"},
                        sizing={"mode": "fixed_shares", "value": qty},
                        execution={"fill": "next_open", "cost_preset": product})


def market():
    prices = [100., 101., 110., 100., 101., 110., 100., 101., 110.]
    stamps = list(pd.date_range("2025-01-02 10:00", periods=6, freq="5min"))
    stamps += list(pd.date_range("2025-01-03 10:00", periods=3, freq="5min"))
    return pd.DataFrame(dict(date=stamps, open=prices, high=prices, close=prices, low=prices, volume=1000))


def replay(df, spec, initial=100000):
    return run_backtest(df, DSLStrategy(spec), initial_capital=initial, commission=.07, slippage=.001,
                        half_spread=.002, risk=RiskConfig.from_spec(spec))


class CostTests(unittest.TestCase):
    def test_carver_and_asymmetric_sides(self):
        self.assertAlmostEqual(cost_sr_units(8, 49.50), .010101, places=6)
        self.assertAlmostEqual(cost_sr_units(80, 62), .080645, places=6)
        delivery = round_trip_cost(100, 110, 100, "india_cnc")
        buy, sell = delivery["sides"]["BUY"], delivery["sides"]["SELL"]
        self.assertEqual(buy["stamp"], 1.5)
        self.assertEqual(sell["stamp"], 0)
        self.assertEqual((buy["stt"], sell["stt"]), (10, 11))
        self.assertEqual((buy["dp"], sell["dp"]), (0, 15.34))
        self.assertEqual(buy["gst"], .06)
        self.assertAlmostEqual(delivery["cash"], sum(delivery["breakdown"].values()))
        self.assertAlmostEqual(delivery["bps"], delivery["cash"])
        intraday = round_trip_cost(100, 110, 100, "india_mis")
        self.assertEqual(intraday["sides"]["BUY"]["stt"], 0)
        self.assertEqual(intraday["sides"]["SELL"]["stt"], 2.75)
        self.assertEqual(intraday["breakdown"]["dp"], 0)
        blocks = round_trip_cost(100, 110, 100, "india_cnc", expected_order_blocks=10)
        self.assertAlmostEqual(blocks["breakdown"]["dp"], 1.534)

    def test_split_execution_cap_and_dp_scope(self):
        ledger = IndiaLedger("india_mis")
        def charge(group, final, book):
            return book.charge("SELL", 100, 500, "2025-01-02", group, final=final)
        first = charge("A", False, ledger)
        second = charge("A", True, IndiaLedger("india_mis", ledger.state))
        self.assertEqual([first["brokerage"], second["brokerage"]], [15, 5])
        full = round_trip_cost(100, 100, 1000, "india_mis")["sides"]["SELL"]
        for component in first:
            self.assertAlmostEqual(first[component] + second[component], full[component])
        ledger = IndiaLedger("india_cnc")
        for i, (day, account, isin, dp) in enumerate([
            ("2025-01-02", "one", "X", 15.34), ("2025-01-02", "one", "X", 0),
            ("2025-01-02", "two", "X", 15.34), ("2025-01-02", "one", "Y", 15.34),
            ("2025-01-03", "one", "X", 15.34),
        ]):
            fees = ledger.charge("SELL", 100, 10, day, str(i), account=account, isin=isin)
            self.assertEqual(fees["dp"], dp)

    def test_prefix_reconciliation_and_paper_restart(self):
        init_db()
        with get_session() as db:
            uid = register_user(db, "costs@example.com", "password123").id
        for product in ("india_cnc", "india_mis"):
            spec, df = strategy(product), market()
            def history(frame):
                result = replay(frame, spec)
                return [{**point, "fills": [f for f in result.fills if f["bar_index"] == i]}
                        for i, point in enumerate(result.equity_curve.to_dict("records"))]
            assert_prefix_invariant(history, df, [1, 2, 3, 5, 6])
            result = replay(df, spec)
            costs = [f["costs"] for f in result.fills]
            self.assertEqual([c["dp"] for c in costs[1::2]], [15.34, 0, 15.34] if product == "india_cnc" else [0]*3)
            self.assertAlmostEqual(result.final_value, 100000 + 3*900 - sum(sum(c.values()) for c in costs))
            self.assertTrue(result.strategy_params["warnings"])
            with get_session() as db:
                sid = start_paper_session(db, uid, df, spec, commission=.07, slippage=.001,
                                          half_spread=.002, initial_capital=100000).id
            for _ in range(len(df)):
                with get_session() as db:
                    view = step_paper_session(db, db.get(PaperSession, sid), df, bars=1)
            self.assertEqual(view["fills"], result.fills)
            self.assertAlmostEqual(view["cash"], result.final_value)
            capped = replay(df[:2], strategy(product, 9999), 10000)
            self.assertGreaterEqual(capped.equity_curve.cash.min(), -1e-8)
            self.assertLess(capped.fills[0]["quantity"], 10000 / capped.fills[0]["price"])

    def test_endpoint_matches_fill_ledger_and_rejects_invalid(self):
        from src.api_server import app
        client = app.test_client()
        path = "/api/research/cost-estimate"
        data = dict(product="india_cnc", buy=101, sell=110, qty=100, commission=.07,
                    slippage=.001, half_spread=.002, daily_icv=50, turnover_per_year=12)
        response = client.post(path, json=data)
        self.assertEqual(response.status_code, 200, response.text)
        costs = response.json["costs"]
        result = replay(market()[:3], strategy())
        self.assertAlmostEqual(costs["detail"]["cash"], 100900 - result.final_value)
        self.assertAlmostEqual(costs["detail"]["cost_sr_units"], costs["detail"]["cash"] / (16*50))
        self.assertAlmostEqual(costs["annual_drag_fraction"], costs["round_trip_fraction"] * 12)
        self.assertTrue(response.json["warnings"])
        for field, val in (("product", "other"), ("buy", -1), ("qty", 0), ("daily_icv", 0),
                           ("sell", "NaN"), ("expected_order_blocks", 0), ("slippage", 1)):
            self.assertEqual(client.post(path, json={**data, field: val}).status_code, 400)
        with self.assertRaises(ValueError):
            validate_spec(strategy("other"))
        with self.assertRaises(ValueError):
            require_live_fixed_sizing(default_spec(execution={"cost_preset": "india_cnc"}))
