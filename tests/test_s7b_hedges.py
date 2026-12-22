"""Reference statistics, sequential hedge state and Pair Lab integration."""

import hashlib
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from causality import assert_prefix_invariant
from test_s6a_portfolio_weights import market, returns

from src.api_server import app
from src.platform.auth import create_token, register_user
from src.platform.data.synthetic import cointegrated_pair
from src.platform.db import get_session, init_db
from src.platform.stats.cointegration import johansen_test, rolling_johansen
from src.platform.stats.johansen_tables import MAX_EIGEN, TRACE
from src.platform.stats.kalman import KalmanHedge, kalman_hedge


class SystemFits(unittest.TestCase):
    def test_all_reference_rows_and_frozen_statistics(self):
        # SHA-256 of ss_ejcp1 and ss_tjcp1 at statsmodels 32011b6, whitespace normalized.
        for array, reference in (
            (MAX_EIGEN, "7c0843472cd6705b379571be81988b69e6fa906f5195ec471763c7d730d7119d"),
            (TRACE, "930eb60187efa471c815e442a13bcb232a125e6595fbfd0f0f3f26bbd2f49a42"),
        ):
            text = "\n".join(" ".join(f"{v:.4f}" for v in row) for row in array)
            self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), reference)
        data = np.random.default_rng(52).normal(size=(200, 3)).cumsum(0)
        fit = johansen_test(data)
        # Independent direct residual projection and nonsymmetric covariance product.
        self.assertEqual(fit["nobs"], 198)
        np.testing.assert_allclose(
            [r["max_eigen"] for r in fit["tests"]], [11.738378741432, 9.203644176359, 2.607356141556]
        )
        np.testing.assert_allclose(
            [r["trace"] for r in fit["tests"]], [23.549379059347, 11.811000317915, 2.607356141556]
        )
        self.assertEqual(fit["tests"][0]["trace_critical"][1], 29.7961)
        self.assertEqual(fit["tests"][2]["max_critical"][1], 3.8415)

    def test_normalization_permutation_and_rolling(self):
        x, y = cointegrated_pair(800, beta=1.5, theta=0.4, seed=4).T
        legs = pd.DataFrame({"Y": y, "X": x})
        vector = johansen_test(legs)["vectors"][0]
        np.testing.assert_allclose(vector, [1, -1.5], atol=0.03)
        reverse = johansen_test(legs[["X", "Y"]], anchor=1)
        np.testing.assert_allclose(reverse["vectors"][0][::-1], vector)
        for bad in (np.column_stack([x, 2 * x]), np.ones((500, 13)), np.ones((30, 1))):
            with self.assertRaises(ValueError):
                johansen_test(bad)

        def run(frame):
            return rolling_johansen(frame, window=50, stride=5)

        sample = legs.iloc[:101]
        assert_prefix_invariant(run, sample, [30, 50, 51, 87])
        np.testing.assert_allclose(run(sample)[100]["vector"], johansen_test(legs.iloc[50:100])["vectors"][0])

    def test_kalman_prediction_units_and_step(self):
        x, y = cointegrated_pair(90, beta=1.5, seed=3).T
        points = kalman_hedge(y, x)
        self.assertAlmostEqual(points[0]["q"], 0.001 + 2 * 0.0001 / 0.9999)
        self.assertEqual(points[0]["innovation"], 1)
        self.assertEqual(points[0]["predicted_beta"], 0)
        self.assertAlmostEqual(points[1]["predicted_beta"], points[0]["beta"])
        self.assertAlmostEqual(points[1]["spread"], y[1] - points[0]["beta"] * x[1] - points[0]["intercept"])
        online = KalmanHedge()
        self.assertEqual(points, [online.step(a, b) for a, b in zip(y, x)])
        for a, b in ((100, 1), (1, 100)):
            rescaled = kalman_hedge(y * a, x * b)
            np.testing.assert_allclose([r["z"] for r in points], [r["z"] for r in rescaled], atol=1e-10)
            self.assertAlmostEqual(rescaled[-1]["beta"], points[-1]["beta"] * a / b)
        self.assertAlmostEqual(
            kalman_hedge(y, x, mode="raw")[0]["q"], 0.001 + (1 + x[0] ** 2) * 0.0001 / 0.9999
        )
        for options in ({"mode": "missing"}, {"delta": 1}, {"ve": 0}, {"delta": float("nan")}):
            with self.assertRaises(ValueError):
                kalman_hedge(y, x, **options)
        assert_prefix_invariant(
            lambda d: kalman_hedge(d.Y, d.X), pd.DataFrame({"Y": y, "X": x}), [1, 2, 35, 71]
        )


class HedgeAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = app.test_client()
        with get_session() as db:
            cls.owner, cls.other = [
                {"Authorization": "Bearer " + create_token(register_user(db, email, "secret12"))}
                for email in ("hedge-owner@example.com", "hedge-other@example.com")
            ]

    def test_private_hedges_and_dimension_limits(self):
        path = "/api/research/cointegration"
        kalman = "/api/research/kalman"
        sample = returns(200)
        with patch(
            "src.platform.http.forecast_routes.panel_for_request", return_value=market(sample)
        ) as fetch:
            for url, body in (
                (path, {"method": "johansen", "symbols": list("ABCDEFGHIJKLM")}),
                (path, {"method": "johansen", "symbols": ["A", "B"], "det_order": 1}),
                (kalman, {"symbols": ["A", "B"], "mode": "unknown"}),
            ):
                self.assertEqual(self.client.post(url, json=body).status_code, 400)
            fetch.assert_not_called()
            res = self.client.post(
                path, json={"method": "johansen", "symbols": list("ABC")}, headers=self.owner
            )
            self.assertEqual(res.status_code, 200, res.text)
            self.assertTrue(res.json["history"])
            self.assertEqual(len(res.json["tests"]), 3)
            fetch.return_value = market(sample[["A", "B"]])
            res = self.client.post(kalman, json={"symbols": ["A", "B"]}, headers=self.owner)
            self.assertEqual(res.status_code, 200, res.text)
            self.assertEqual(len(res.json["history"]), 200)
            self.assertEqual(
                self.client.get(f"/api/analytics/runs/{res.json['run_id']}", headers=self.other).status_code,
                404,
            )
