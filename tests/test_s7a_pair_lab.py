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

    def test_holdout_lock_keeps_pair_lab_off_reserved_bars(self):
        with get_session() as db:
            owner = {
                "Authorization": "Bearer "
                + create_token(register_user(db, "pair-holdout@example.com", "secret12"))
            }
        dates = pd.bdate_range(end="2025-05-16", periods=620)
        levels = 200 + cointegrated_pair(len(dates), beta=1.2, theta=0.2, seed=9)
        frames = {}
        for i, name in enumerate("AB"):
            close = levels[:, i]
            frames[name] = pd.DataFrame(
                {
                    "date": dates,
                    "open": close + 0.1,
                    "close": close,
                    "high": close + 1,
                    "low": close - 1,
                    "volume": 1000.0,
                }
            )
        spec = {
            "universe": {"symbols": ["A"], "timeframe": "1d"},
            "forecast": {"rules": [{"type": "no_rule_long"}]},
        }
        common = {"source": "yahoo", "timeframe": "1d", "lookback": 620, "lag": 1}
        pair = {**common, "symbols": ["A", "B"]}
        single = {**common, "symbol": "A"}

        def fetch(adapter, symbol, timeframe="1d", lookback=120, start=None, end=None, **_options):
            frame = frames[symbol].copy()
            if start is not None:
                frame = frame.loc[frame.date >= pd.Timestamp(start)]
            if end is not None:
                frame = frame.loc[frame.date <= pd.Timestamp(end)]
            return (frame.tail(lookback) if lookback else frame).reset_index(drop=True)

        with patch("src.platform.marketdata.yahoo.YahooIndiaAdapter.fetch_ohlcv", fetch):
            locked = self.client.post(
                "/api/research/walk-forward-v2",
                headers=owner,
                json={**common, "symbol": "A", "spec": spec, "train_bars": 252, "folds": 3},
            )
            self.assertEqual(locked.status_code, 200, locked.text)
            self.assertEqual(locked.json["holdout"]["cutoff"], 496)
            self.assertEqual(locked.json["holdout"]["first_date"][:10], "2024-11-26")

            blocked = self.client.post(
                "/api/research/cointegration", headers=owner, json={**pair, "spec": spec}
            )
            self.assertEqual(blocked.status_code, 400, blocked.json.get("error"))
            self.assertIn("holdout", blocked.json["error"].lower())
            blocked_adf = self.client.post(
                "/api/research/stationarity", headers=owner, json={**single, "spec": spec}
            )
            self.assertEqual(blocked_adf.status_code, 400, blocked_adf.json.get("error"))
            self.assertIn("holdout", blocked_adf.json["error"].lower())

            cropped = self.client.post("/api/research/cointegration", headers=owner, json=pair)
            self.assertEqual(cropped.status_code, 200, cropped.text)
            self.assertEqual(cropped.json["sample"]["end"], "2024-11-25")
            self.assertLessEqual(cropped.json["sample"]["bars"], 496)
            cropped_adf = self.client.post("/api/research/stationarity", headers=owner, json=single)
            self.assertEqual(cropped_adf.status_code, 200, cropped_adf.text)
            self.assertEqual(cropped_adf.json["sample"]["end"], "2024-11-25")
            cadf = cropped.json["tests"][0]["statistic"]

            development = self.client.post(
                "/api/research/cointegration",
                headers=owner,
                json={**pair, "end": "2024-11-25"},
            )
            self.assertEqual(development.status_code, 200, development.text)
            self.assertEqual(development.json["sample"]["end"], "2024-11-25")
            self.assertEqual(development.json["tests"][0]["statistic"], cadf)

            other = self.client.post(
                "/api/research/cointegration", headers=self.other, json=pair
            )
            self.assertEqual(other.status_code, 200, other.text)
            self.assertEqual(other.json["sample"]["end"], "2025-05-16")

            mild = {name: frame.copy() for name, frame in frames.items()}
            holdout = mild["A"].date >= "2024-11-26"
            mild["A"].loc[holdout, "close"] += 0.01
            frames = mild
            still_blocked = self.client.post(
                "/api/research/cointegration", headers=owner, json={**pair, "spec": spec}
            )
            self.assertEqual(still_blocked.status_code, 400, still_blocked.json.get("error"))
            self.assertIn("holdout", still_blocked.json["error"].lower())
            mild_crop = self.client.post("/api/research/cointegration", headers=owner, json=pair)
            self.assertEqual(mild_crop.status_code, 200, mild_crop.text)
            self.assertEqual(mild_crop.json["sample"]["end"], "2024-11-25")
            self.assertEqual(mild_crop.json["tests"][0]["statistic"], cadf)
            mild_adf = self.client.post("/api/research/stationarity", headers=owner, json=single)
            self.assertEqual(mild_adf.status_code, 200, mild_adf.text)
            self.assertEqual(mild_adf.json["sample"]["end"], "2024-11-25")

            shocked = {name: frame.copy() for name, frame in frames.items()}
            shocked["A"].loc[shocked["A"].date >= "2024-11-26", ["open", "high", "low", "close"]] *= 4
            frames = shocked
            shock_blocked = self.client.post(
                "/api/research/cointegration", headers=owner, json={**pair, "spec": spec}
            )
            self.assertEqual(shock_blocked.status_code, 400, shock_blocked.json.get("error"))
            self.assertIn("holdout", shock_blocked.json["error"].lower())
            shock_crop = self.client.post("/api/research/cointegration", headers=owner, json=pair)
            self.assertEqual(shock_crop.status_code, 200, shock_crop.text)
            self.assertEqual(shock_crop.json["sample"]["end"], "2024-11-25")
            self.assertEqual(shock_crop.json["tests"][0]["statistic"], cadf)
            shock_adf = self.client.post(
                "/api/research/stationarity", headers=owner, json={**single, "spec": spec}
            )
            self.assertEqual(shock_adf.status_code, 400, shock_adf.json.get("error"))
