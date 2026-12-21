"""Frozen unit-root references and Pair Lab data boundaries."""

import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from causality import assert_prefix_invariant
from test_s6a_portfolio_weights import market, returns

from src.api_server import app
from src.indicators import TechnicalIndicators
from src.platform.auth import create_token, register_user
from src.platform.data.synthetic import cointegrated_pair, ou_process
from src.platform.db import get_session, init_db
from src.platform.stats.cointegration import cadf_test, rolling_diagnostics
from src.platform.stats.ols import ols
from src.platform.stats.stationarity import (
    adf_test,
    critical_values,
    half_life,
    hurst,
    variance_ratio_test,
)


class Diagnostics(unittest.TestCase):
    def test_finite_sample_tables_and_book(self):
        for legs, exact, book in (
            (1, [-3.497501033, -2.89090644, -2.5824349], [-3.458, -2.871, -2.594]),
            (2, [-4.0093117, -3.3979133, -3.087134], [-3.880, -3.359, -3.038]),
        ):
            np.testing.assert_allclose(list(critical_values(100, legs).values()), exact, atol=1e-10, rtol=0)
            np.testing.assert_allclose(list(critical_values(1000, legs).values()), book, rtol=0.02)

    def test_regression_and_lag(self):
        y = [1, 4, 3, 6, 2, 3, 3, 7, 2, 5, 3, 7, 4, 6, 1, 2, 4, 1, 6, 4]
        fit = adf_test(y, lag=1)
        self.assertEqual(fit["nobs"], 18)
        self.assertAlmostEqual(fit["statistic"], -2.73762280971892)
        self.assertFalse(fit["reject_5pct"])
        self.assertEqual(fit["critical"], critical_values(18, 1))
        x = [2, 5, 6, 3, 4, 1, 4, 1, 3, 4, 3, 7, 2, 5, 4, 2, 3, 4, 1, 3]
        # Frozen normal-equation result: 18 rows, no second intercept, 16 residual df.
        self.assertAlmostEqual(cadf_test(y, x, lag=1)["statistic"], -2.8422632982163307)
        # AR(2) with a nonzero coefficient on lagged differences.
        u = np.random.default_rng(14).standard_normal(250)
        for i in range(2, len(u)):
            u[i] += 1.2 * u[i - 1] - 0.45 * u[i - 2]
        fitted = adf_test(u)
        self.assertEqual(fitted["lag"], 1)
        self.assertEqual(fitted["aic_nobs"], 234)
        self.assertEqual(fitted["nobs"], 248)
        with self.assertRaises(ValueError):
            ols(y, np.ones((20, 2)))
        for invalid in ([1, 2], np.ones(50), np.arange(50), [1, 2, np.nan] * 20):
            with self.assertRaises(ValueError):
                adf_test(invalid)

    def test_signed_spread_half_life_and_variance_ratio(self):
        y = ou_process(4000, theta=0.2, seed=4)
        self.assertAlmostEqual(half_life(y), np.log(2) / 0.2, delta=0.5)
        self.assertIsNone(half_life(1.03 ** np.arange(60)))
        self.assertTrue(np.isfinite(hurst(y)))
        for x in (np.ones(50), [1, 2], np.arange(50)):
            self.assertTrue(np.isnan(TechnicalIndicators.hurst_exponent(pd.Series(x))))
        # Increments 1, -1, 1, -1, 2, -2: SS1=12, overlapping SS2=1.
        vr = variance_ratio_test([0, 1, 0, 1, 0, 2, 0], 2)
        self.assertAlmostEqual(vr["ratio"], 1 / 16)
        self.assertAlmostEqual(vr["z"], -15 / 16 * np.sqrt(6))

    def test_orderings_and_prior_only_rolling_fits(self):
        x, y = cointegrated_pair(101, beta=1.5, theta=0.3, seed=5).T
        fit = cadf_test(y, x, lag=2)
        self.assertEqual(fit["critical"], critical_values(100, 2))
        self.assertEqual(fit["nobs"], 98)
        self.assertNotAlmostEqual(fit["statistic"], cadf_test(x, y, lag=2)["statistic"])
        with self.assertRaises(ValueError):
            cadf_test(x, 2 * x)
        data = pd.DataFrame({"Y": y, "X": x})
        data.loc[51, "X"] = np.nan
        run = lambda frame: rolling_diagnostics(frame, window=30, lag=2)
        history = run(data)
        self.assertAlmostEqual(history[30]["beta"], cadf_test(y[:30], x[:30], lag=2)["beta"])
        self.assertIsNone(history[81])
        self.assertIsNotNone(history[82]["hurst"])
        self.assertIsNotNone(history[82]["half_life"])
        assert_prefix_invariant(run, data, [15, 31, 51, 52, 82, 95])


class PairAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = app.test_client()
        with get_session() as db:
            cls.owner, cls.other = [
                {"Authorization": "Bearer " + create_token(register_user(db, email, "secret12"))}
                for email in ("pair-owner@example.com", "pair-other@example.com")
            ]

    def test_sample_transform_and_private_watchlist(self):
        pair = "/api/research/cointegration"
        wid = self.client.post("/api/watchlists", headers=self.owner, json={"symbols": ["A", "B"]}).json[
            "watchlist"
        ]["id"]
        panel = market(returns(120)[["A", "B"]])
        panel.tradable.iloc[18, 0] = False
        with patch("src.platform.http.forecast_routes.panel_for_request", return_value=panel) as fetch:
            for data, headers, code in (
                ({"watchlist_id": wid}, {}, 401),
                ({"watchlist_id": wid}, self.other, 404),
                ({"symbols": ["A"]}, {}, 400),
                ({"symbols": ["A", "B"], "lag": -1}, {}, 400),
                ({"symbols": ["A", "B"], "method": "unknown"}, {}, 400),
                ({"symbols": ["A", "B"], "lookback": 5001}, {}, 413),
            ):
                self.assertEqual(self.client.post(pair, json=data, headers=headers).status_code, code)
            fetch.assert_not_called()
            response = self.client.post(pair, headers=self.owner, json={"watchlist_id": wid, "lag": 1})
            self.assertEqual(response.status_code, 200, response.text)
            report = response.json
            self.assertEqual(report["sample"]["bars"], 101)
            self.assertEqual(report["sample"]["gaps"], 1)
            self.assertEqual(report["sample"]["dropped"], 19)
            self.assertEqual([t["y"] for t in report["tests"]], ["A", "B"])
            y, x = np.log(panel.close.iloc[19:].to_numpy()).T
            self.assertAlmostEqual(report["tests"][0]["statistic"], cadf_test(y, x, lag=1)["statistic"])
            url = f"/api/analytics/runs/{report['run_id']}"
            self.assertEqual(self.client.get(url, headers=self.other).status_code, 404)
            self.assertEqual(
                self.client.get(url, headers=self.owner).json["result"]["tests"], report["tests"]
            )
            panel.tradable.iloc[-5, 0] = False
            self.assertEqual(self.client.post(pair, json={"symbols": ["A", "B"]}).status_code, 422)
        with patch(
            "src.platform.http.forecast_routes.panel_for_request", return_value=market(returns(120)[["A"]])
        ):
            response = self.client.post(
                "/api/research/stationarity", json={"symbol": "A", "transform": "levels"}
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json["transform"], "levels")
            self.assertIn("variance_ratio", response.json["tests"][0])
