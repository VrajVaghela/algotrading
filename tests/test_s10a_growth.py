"""Book examples, numerical failure and training-boundary tests for risk scenarios."""

import math
import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from causality import assert_prefix_invariant

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/growth.db")

from src.api_server import app
from src.platform.auth import create_token, register_user
from src.platform.db import get_session, init_db
from src.platform.portfolio_risk.allocator import scenario
from src.platform.portfolio_risk.kelly import solve
from src.platform.portfolio_risk.leverage import growth


class Kelly(unittest.TestCase):
    def test_chapter_six_and_example_8_2(self):
        result = solve([0.07231], [[0.1691**2]], cap=3)
        self.assertAlmostEqual(result["constrained"]["weights"][0], 2.528, delta=0.01)
        result = solve([0.30, 0.60], np.diag([0.26**2, 0.35**2]), cap=2)
        self.assertEqual(result["constrained"]["weights"], [0, 2])
        self.assertAlmostEqual(result["constrained"]["growth"], 0.955)
        self.assertLessEqual(result["residual"], 1e-7)
        self.assertIn("gross_cap", result["binding"])
        self.assertGreater(result["constrained"]["growth"], 0.8168)

    def test_signed_half_and_projection(self):
        self.assertEqual(
            solve([1, -2], np.eye(2), cap=5, long_only=False)["constrained"]["weights"], [1, -2]
        )
        self.assertEqual(
            solve([1, -2], np.eye(2), cap=2, long_only=False)["constrained"]["weights"], [0.5, -1.5]
        )
        self.assertEqual(solve([1, 2], np.eye(2), half=True)["constrained"]["weights"], [0.25, 0.75])
        self.assertEqual(solve([0.25, -2], np.eye(2))["constrained"]["idle_cash"], 0.75)
        self.assertEqual(solve([-1, -2], np.eye(2))["constrained"]["gross"], 0)
        self.assertEqual(solve([1, 2], np.eye(2), cap=0)["constrained"]["gross"], 0)
        redundant = solve([0.12, 0.12], np.ones((2, 2)))
        self.assertGreater(redundant["ridge"], 0)
        self.assertAlmostEqual(redundant["condition"], 101)
        with self.assertRaises(ValueError):
            solve([1, 2], [[1, 2], [2, 1]])
        with self.assertRaisesRegex(ValueError, "converge"):
            solve([1, 2], np.eye(2), max_iterations=1)

    def test_disjoint_as_of_training_prefix(self):
        frame = pd.DataFrame(np.random.default_rng(17).normal(0.001, 0.02, (18, 2)))

        def run(data):
            rows = data.to_numpy().tolist()
            out = [None] * 3
            for n in range(4, len(rows) + 1):
                params = {"returns": rows, "train_bars": n}
                allocation = scenario("allocate", params)
                leverage = scenario(
                    "leverage", {**params, "weights": [0.4, 0.6], "draws": 5, "points": 4, "horizon": 7}
                )
                out.append((allocation["constrained"], allocation["alternatives"], leverage["curve"]))
            return out

        assert_prefix_invariant(run, frame, [4, 8, 14])


class Leverage(unittest.TestCase):
    def test_drawdown_from_initial_peak_and_ruin(self):
        result = growth([-0.2, 0.5, 0.4], budget=0.1, cap=5, points=11, seed=77, horizon=1)
        self.assertEqual(result["one_period_bound"], 0.5)
        self.assertEqual(result["feasible_ceiling"], 0.5)
        self.assertEqual(result["best"]["historical"], 0.5)
        self.assertIn("ruin", result["curve"][-1]["violations"])
        self.assertIsNone(result["curve"][-1]["historical"])
        row = result["curve"][1]
        self.assertAlmostEqual(row["max_drawdown"], 0.1)
        self.assertAlmostEqual(row["historical"], np.mean(np.log([0.9, 1.25, 1.2])))
        no_loss = growth([0.01, 0.2, 0.4])
        self.assertIsNone(no_loss["one_period_bound"])
        self.assertIn("undefined", no_loss["warnings"][-1])

    def test_seeded_paths_and_portfolio_loss_bound(self):
        params = {
            "train_bars": 3,
            "returns": [[-0.5, 0.1], [0.2, 0.4], [0.3, 0.1], [-0.9, -0.9]],
            "weights": [0.5, 0.5],
            "horizon": 4,
            "budget": 0.1,
            "seed": 20,
            "draws": 100,
            "cap": 1,
        }
        report = scenario("leverage", params)
        self.assertEqual(report, scenario("leverage", params))
        self.assertEqual(report["one_period_bound"], 0.5)
        self.assertLess(report["feasible_ceiling"], 0.5)
        self.assertIn("simulated_drawdown", report["binding"])
        for row in report["curve"]:
            if not row["violations"]:
                self.assertLessEqual(row["p95_drawdown"], 0.1 + 1e-12)
                self.assertTrue(math.isfinite(row["empirical"]))


class API(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        with get_session() as db:
            cls.headers = {
                "Authorization": "Bearer "
                + create_token(register_user(db, "growth@example.com", "password"))
            }
            cls.other = {
                "Authorization": "Bearer "
                + create_token(register_user(db, "other-growth@example.com", "password"))
            }

    def test_reports_are_private_and_training_only(self):
        client = app.test_client()
        for kind in ("kelly", "allocate", "leverage"):
            response = client.post(
                "/api/risk/" + kind,
                headers=self.headers,
                json={"returns": [0.1, 0.3, -0.1, 0.2, 0.7], "period": "weekly"},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json["train_bars"], 4)
            url = f"/api/analytics/runs/{response.json['run_id']}"
            self.assertEqual(client.get(url, headers=self.other).status_code, 404)
            self.assertEqual(
                client.get(url, headers=self.headers).json["params"]["returns"], [0.1, 0.3, -0.1, 0.2]
            )

    def test_limits_invalid_moments_and_solver_failure(self):
        client = app.test_client()
        for path, payload, status in (
            ("kelly", {"means": [0.1], "covariance": [[0]]}, 400),
            ("kelly", {"returns": [0.1, True, 0.2]}, 400),
            ("allocate", {"returns": [[0.1, 0.2], [0.2]], "train_bars": 2}, 400),
            ("allocate", {"returns": [0.2, 0.4]}, 422),
            ("leverage", {"returns": [0.1, 0.2, 0.3], "draws": 500, "horizon": 500}, 413),
            ("leverage", {"returns": [0.1, 0.2, 0.3], "weights": [0.4]}, 400),
            ("kelly", {"returns": [0.1, 0.2, 0.3], "execution_mode": "live"}, 400),
        ):
            result = client.post("/api/risk/" + path, json=payload)
            self.assertEqual(result.status_code, status, result.text)
            self.assertNotIn("constrained", result.json)
        with patch(
            "src.platform.portfolio_risk.allocator.solve", side_effect=ValueError("Did not converge")
        ):
            result = client.post("/api/risk/allocate", json={"returns": [0.1, 0.2, 0.3]})
            self.assertEqual(result.status_code, 400)
            self.assertNotIn("alternatives", result.json)
