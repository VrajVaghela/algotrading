"""As-of analytics, calendar aggregation, route isolation and stored reports."""

import json
import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/sheets.db")

from causality import assert_prefix_invariant
from src.api_server import app
from src.performance import PerformanceAnalyzer
from src.platform.analytics.metrics import drawdowns, benchmark_metrics, turnover, risk_metrics
from src.platform.analytics.tearsheet import build_tearsheet
from src.platform.auth import create_token, register_user
from src.platform.db import init_db, get_session
from src.platform.dsl import default_spec
from src.platform import limits


class Metrics(unittest.TestCase):
    def test_drawdown_and_tail(self):
        for path, dd, duration in [([100, 110, 99, 121], -10, 1),
                                   ([100, 50, 1000, 800], -50, 1),
                                   ([100, 90, 100, 95, 96, 88], -12, 3)]:
            result = drawdowns(pd.Series(path))
            self.assertAlmostEqual(result["max_drawdown_pct"], dd)
            self.assertEqual(result["longest_underwater"], duration)
            legacy = PerformanceAnalyzer()._calculate_risk_metrics(pd.DataFrame({"equity": path}))
            self.assertEqual(legacy["max_drawdown_pct"], dd)

    def test_risk_policy_and_comparison(self):
        r = pd.Series([.02, .01, -.03, .04])
        self.assertIsNone(risk_metrics(r*0)["sharpe"])
        self.assertAlmostEqual(benchmark_metrics(r, 2*r, 0)["beta"], .5)
        self.assertAlmostEqual(risk_metrics(r)["sharpe"], np.sqrt(252)*(r.mean()-.05/252)/r.std())
        for policy in ("intraday", "self_financing_ex_interest"):
            self.assertAlmostEqual(risk_metrics(r, financing=policy)["sharpe"], np.sqrt(252)*r.mean()/r.std())
        self.assertEqual(turnover(1200, 50, 252), 12)
        self.assertIsNone(turnover(10, 0, 252))

    def test_daily_initial_capital_and_calendar(self):
        marks = pd.DataFrame({"date": pd.to_datetime(["2025-01-01 09:00", "2025-01-01 15:00",
                                                       "2025-01-02 15:00", "2025-02-01 15:00"]),
                              "equity": [105, 110, 99, 118.8]})
        sheet = build_tearsheet(marks, initial_capital=100)
        self.assertAlmostEqual(sheet["daily"][0]["return"], .10)
        self.assertAlmostEqual(sheet["monthly"]["2025-01"], -.01)
        self.assertAlmostEqual(sheet["yearly"]["2025"], .188)
        self.assertEqual(sheet["monthly_hit_rate"], .5)
        self.assertIsNone(sheet["benchmark"])
        self.assertEqual(sheet["risk"]["longest_underwater"], 1)
        self.assertTrue(sheet["rate"]["assumed"])

    def test_benchmark_and_as_of_rate(self):
        days = pd.bdate_range("2025-01-02", periods=7)
        r = np.array([0, .01, -.02, .03, .02, -.01, .04])
        marks = pd.DataFrame(dict(date=days, equity=100 * (1+r).cumprod()))
        benchmark = pd.DataFrame(dict(date=days, close=100 * (1+2*r).cumprod())).drop(index=3)
        result = build_tearsheet(marks, initial_capital=100, benchmark=benchmark,
                                 annual_rate=.06, rate_as_of="2025-01-01")
        self.assertEqual(result["benchmark"]["observations"], 4)
        self.assertAlmostEqual(result["benchmark"]["beta"], .5)
        self.assertAlmostEqual(result["benchmark"]["alpha"], -.03)
        self.assertAlmostEqual(result["rate"]["daily_deduction"], .06/252)
        with self.assertRaises(ValueError):
            build_tearsheet(marks, initial_capital=100, annual_rate=.06, rate_as_of="2025-01-03")

    def test_prefix_risk_and_matching_fills(self):
        df = pd.DataFrame({"date": pd.bdate_range("2024-01-02", periods=160),
                           "equity": 100 + np.arange(160)*.1 + np.sin(np.arange(160))})
        def history(frame):
            fills = [{"date": str(row.date), "costs": {"brokerage": 1.}, "quantity": 1., "action": "BUY"}
                     for row in frame.iloc[::32].itertuples()]
            return build_tearsheet(frame, initial_capital=100, fills=fills)["daily"]
        assert_prefix_invariant(history, df, [1, 32, 125, 126, 143])
        series = history(df)
        self.assertIsNone(series[124]["rolling_sharpe"])
        self.assertIsNotNone(series[125]["rolling_sharpe"])
        self.assertAlmostEqual(series[-1]["gross_equity"] - series[-1]["equity"], 5)


class SheetsAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        init_db()
        cls.client = app.test_client()
        with get_session() as db:
            cls.owner, cls.other = [
                {"Authorization": "Bearer " + create_token(register_user(db, email, "password123"))}
                for email in ("sheet-owner@example.com", "sheet-other@example.com")]
        cls.path = "/api/analytics/tearsheet"
        cls.body = {"source": "csv", "spec": default_spec(execution={"fill": "next_open"})}
        c = 100. + 5 * np.sin(np.arange(160) / 5)
        cls.df = pd.DataFrame(dict(date=pd.bdate_range("2025-01-02", periods=len(c)), close=c,
                                   open=c, high=c+1, low=c-1, volume=200.))

    def setUp(self):
        self.enterContext(patch("src.api_server.get_data", return_value=self.df))

    def test_persisted_owner_and_missing_benchmark(self):
        with patch("src.platform.marketdata.yahoo.YahooIndiaAdapter.fetch_ohlcv",
                   side_effect=limits.ProviderUnavailable("offline")):
            response = self.client.post(self.path, headers=self.owner, json={**self.body, "benchmark": "NIFTY 50"})
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json
        self.assertIsNone(data["tearsheet"]["benchmark"])
        self.assertTrue(any("benchmark" in w.lower() for w in data["tearsheet"]["warnings"]))
        json.dumps(data, allow_nan=False)
        url = f"/api/analytics/runs/{data['run_id']}"
        self.assertEqual(self.client.get(url, headers=self.other).status_code, 404)
        self.assertEqual(self.client.get(url).status_code, 401)
        self.assertEqual(self.client.get(url, headers=self.owner).json["result"], data["tearsheet"])
        replay = self.client.post("/api/backtest/dsl", json=self.body, headers=self.owner)
        self.assertIn("analytics_v2", replay.json)
        self.assertIn("metrics", replay.json)
        self.assertEqual(replay.json["analytics_v2"]["sharpe"], data["tearsheet"]["risk"]["sharpe"])

    def test_paper_sheet_and_input_guards(self):
        start = self.client.post("/api/paper/start", json=self.body, headers=self.owner)
        sid = start.json["session"]["id"]
        body = {"paper_session_id": sid}
        for headers, expected in ((self.other, 404), ({}, 401), (self.owner, 422)):
            self.assertEqual(self.client.post(self.path, headers=headers, json=body).status_code, expected)
        step = self.client.post(f"/api/paper/{sid}/step", headers=self.owner, json={"bars": 30})
        self.assertEqual(step.status_code, 200, step.text)
        sheet = self.client.post(self.path, headers=self.owner, json=body)
        self.assertEqual(sheet.status_code, 200, sheet.text)
        self.assertEqual(sheet.json["tearsheet"]["daily"][-1]["equity"], step.json["session"]["equity"])
        for override, expected in (({"financing": "pairs"}, 400), ({"lookback": 5001}, 413),
                                   ({"annual_rate": "NaN"}, 400), ({"benchmark": "arbitrary"}, 400)):
            self.assertEqual(self.client.post(self.path, json={**self.body, **override}).status_code, expected)
