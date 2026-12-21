"""Causal hedge units, joint fills and persisted spread state."""

import json
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from causality import assert_prefix_invariant
from test_s6a_portfolio_weights import market

from src.api_server import app
from src.platform.auth import create_token, register_user
from src.platform.db import get_session, init_db
from src.platform.dsl import validate_spec
from src.platform.library import get_builtin
from src.platform.nl import compile_natural_language
from src.platform.portfolio.runner import PortfolioReplay, PortfolioSpec, run_portfolio
from src.platform.stats.kalman import kalman_hedge
from src.platform.strategies.spreads import observations, sensitivities, signal


def prices(n=98):
    rng = np.random.default_rng(65)
    x, w = 90 + rng.normal(0, 2, (2, n)).cumsum(axis=1)
    y = 2 * x + 12 + rng.normal(0, 4, n)
    return pd.DataFrame({"X": x, "Y": y, "W": w}, index=pd.bdate_range("2024-01-03", periods=n))


def panel(data):
    return market(data.pct_change().fillna(data.iloc[0] / 100 - 1))


def system(method="ols", transform="price", triplet=False, **options):
    spec = get_builtin("builtin_pair_kalman")["spec"]
    spec["universe"]["symbols"] = ["Y", "X", "W"] if triplet else ["Y", "X"]
    spec["forecast"]["rules"][0]["params"] = dict(
        method=method, transform=transform, window=30, vol_window=8, **options
    )
    return spec


class SpreadTests(unittest.TestCase):
    def test_local_hedge_and_unit_vol(self):
        np.testing.assert_allclose(sensitivities("log", [1, -2], [40, 10]), [1 / 40, -0.2])
        np.testing.assert_allclose(sensitivities("ratio", None, [40, 10]), [0.1, -0.4])
        values = prices()[["Y", "X"]].to_numpy(copy=True)
        points = observations(values, {"window": 30, "vol_window": 8})
        beta = np.polyfit(values[:30, 1], values[:30, 0], 1)[0]
        np.testing.assert_allclose(points[30]["hedge"], [1, -beta])
        x = np.arange(31.0) + 100
        noise = np.tile([1.0, -2.0, 1.0], 11)[:31]  # Orthogonal to both the slope and intercept.
        exact = observations(np.column_stack((2 * x + 12 + noise, x)), {"window": 30})
        np.testing.assert_allclose(exact[30]["hedge"], [1, -2])
        pnl = [points[j]["hedge"] @ (values[j + 1] - values[j]) for j in range(30, 38)]
        self.assertIsNone(points[38]["unit_vol"])
        self.assertAlmostEqual(points[39]["unit_vol"], np.std(pnl, ddof=1))
        values[40] = values[39]
        points = observations(values, {"window": 30, "vol_window": 8})
        self.assertNotEqual(points[40]["hedge"][1], points[39]["hedge"][1])
        self.assertEqual(points[40]["unit_pnl"], 0)

    def test_kalman_crossings_and_prediction(self):
        values = prices()[["Y", "X"]].to_numpy()
        points = observations(values, {"method": "kalman"})
        expected = kalman_hedge(*values.T)
        for point, ref in zip(points, expected):
            self.assertAlmostEqual(point["z"], ref["z"])
            self.assertAlmostEqual(point["hedge"][1], -ref["predicted_beta"])
        for old, z, wanted in [
            (0, -1.1, 10),
            (0, 1.1, -10),
            (2, -1, 10),
            (-2, 1, -10),
            (2, -0.9, 0),
            (-2, 0.9, 0),
            (2, 2, 0),
            (-2, -2, 0),
        ]:
            self.assertEqual(signal(old, z, True), wanted)

    def test_each_method_prefix_and_atomic_rejection(self):
        for method, transform, triplet in [
            ("ols", "price", False),
            ("ols", "log", True),
            ("johansen", "price", True),
            ("johansen", "log", False),
            ("kalman", "price", False),
            ("ratio", "ratio", False),
        ]:
            with self.subTest(method=method, transform=transform):
                cfg = PortfolioSpec.parse(system(method, transform, triplet, max_hold=2))
                data = prices().iloc[:, : len(cfg.instruments)]

                def run(frame, cfg=cfg):
                    return run_portfolio(panel(frame), cfg).history

                history = run(data)
                assert_prefix_invariant(run, data, [30, 44, 80])
                first = next(p for p in history if p["fills"])
                self.assertEqual(len(first["fills"]), len(cfg.instruments))
                replay = PortfolioReplay(panel(data), cfg)
                for i in range(first["bar_index"] + 1):
                    replay.step(i)
                restarted = PortfolioReplay(panel(data), cfg, json.loads(json.dumps(replay.book.state)))
                remaining = range(first["bar_index"] + 1, len(history))
                self.assertEqual([restarted.step(i) for i in remaining], history[remaining.start :])
                decision = history[first["bar_index"] - 1]
                d = decision["detail"]["Y"]
                self.assertAlmostEqual(
                    d["desired_units"], d["forecast"] * decision["capital"] * 0.2 / 160 / d["unit_vol"]
                )
                missing = panel(data)
                missing.open.loc[missing.index[first["bar_index"]], "X"] = np.nan
                row = run_portfolio(missing, cfg).history[first["bar_index"]]
                self.assertEqual(row["fills"], [])
                self.assertFalse(any(row["positions"].values()))
                if transform == "ratio":
                    missing.open.loc[missing.index[first["bar_index"]], "X"] = 50.0
                    rejected = run_portfolio(missing, cfg).history[first["bar_index"]]
                    self.assertEqual(rejected["detail"]["Y"]["fill_status"], "batch_rejected")
                    self.assertEqual(rejected["fills"], [])
                if method == "ols" and not triplet:
                    self.assertLess(first["positions"]["X"] * first["positions"]["Y"], 0)
                    self.assertTrue(any(p["detail"]["Y"]["reason"] == "expiry" for p in history))

    def test_reject_invalid_methods_and_mixed_units(self):
        for spec in [
            system("kalman", "log"),
            system("kalman", triplet=True),
            system("ratio", "ratio", True),
            system("johansen", lag=9),
            system("ols", beta=1),
            system("invalid"),
            {**system(), "constraints": {"allow_short": False}},
        ]:
            with self.assertRaises(ValueError):
                validate_spec(spec)
        prompt = compile_natural_language("Kalman pair INFY TCS")["spec"]
        self.assertEqual(prompt["universe"]["symbols"], ["INFY", "TCS"])
        self.assertEqual(prompt["forecast"]["rules"][0]["params"]["method"], "kalman")

    def test_saved_pair_restart_and_live_refusal(self):
        init_db()
        with get_session() as db:
            owner = register_user(db, "spread@example.com", "secret12")
            headers = {"Authorization": "Bearer " + create_token(owner)}
            other = register_user(db, "other-spread@example.com", "secret12")
            other_headers = {"Authorization": "Bearer " + create_token(other)}
        client = app.test_client()
        spec = system("kalman", max_hold=4)
        with (
            patch(
                "src.platform.http.forecast_routes.panel_for_request",
                return_value=panel(prices()[["X", "Y"]]),
            ),
            patch("src.platform.paper.get_broker") as broker,
        ):
            saved = client.post("/api/strategies", headers=headers, json={"spec": spec})
            self.assertEqual(saved.status_code, 200, saved.text)
            url = "/api/strategies/" + str(saved.json["strategy"]["id"])
            self.assertEqual(client.get(url, headers=other_headers).status_code, 404)
            payload = {"source": "yahoo", "spec": client.get(url, headers=headers).json["strategy"]["spec"]}
            test = client.post("/api/backtest/dsl", headers=headers, json=payload)
            self.assertEqual(test.status_code, 200, test.text)
            self.assertEqual(test.json["spec"]["universe"]["symbols"], ["Y", "X"])
            self.assertTrue(test.json["fills"])
            start = client.post("/api/paper/start", headers=headers, json=payload)
            self.assertEqual(start.status_code, 200, start.text)
            url = f"/api/paper/{start.json['session']['id']}/step"
            k = test.json["fills"][0]["bar_index"]
            for n in (k, 1, len(prices()) - k - 1):
                view = client.post(url, headers=headers, json={"bars": n})
                self.assertEqual(view.status_code, 200, view.text)
            self.assertEqual(view.json["session"]["equity_curve"], test.json["portfolio"]["history"])
            self.assertNotEqual(
                client.post(
                    "/api/paper/start", headers=headers, json={**payload, "execution_mode": "live"}
                ).status_code,
                200,
            )
            broker.assert_not_called()
