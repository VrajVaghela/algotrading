"""Independent tangency checks, clock boundaries, fallback provenance and owner scope."""

import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/portfolio.db")

from causality import assert_prefix_invariant

from src.api_server import app
from src.platform import limits
from src.platform.auth import create_token, register_user
from src.platform.data.panel import load_panel
from src.platform.db import get_session, init_db
from src.platform.portfolio.idm import correlation_inputs, idm
from src.platform.portfolio.weights import (
    bootstrap_weights,
    check_portfolio_work,
    fit_schedule,
    subsystem_returns,
    tangency,
)


def returns(n=350):
    x = np.random.default_rng(9).normal(0.001, 0.012, (n, 3))
    return pd.DataFrame(x, index=pd.bdate_range("2024-05-01", periods=n), columns=list("ABC"))


def market(frame):
    frames = {}
    for name, series in frame.items():
        close = 100 * (1 + series).cumprod()
        frames[name] = pd.DataFrame(
            {
                "date": frame.index,
                "open": close,
                "close": close,
                "high": close + 1,
                "low": close - 1,
                "volume": 1000.0,
            }
        ).reset_index(drop=True)
    return load_panel(list(frames), frames=frames, lookback=len(frame))


class Allocation(unittest.TestCase):
    def test_solver_grid_and_binding(self):
        for rho in (0.2, 0.999):
            cov = np.array([[1, rho, 0], [rho, 1, 0], [0, 0, 1.0]])
            mu = np.array([0.2, 0.1, 0.12])
            report = tangency(mu, cov)
            w = np.array(report["weights"])
            self.assertAlmostEqual(w.sum(), 1)
            self.assertTrue((w >= 0).all())
            self.assertLessEqual(report["residual"], 1e-7)
            if rho > 0.9:
                self.assertEqual(w[1], 0)
            c = cov + report["ridge"] * np.eye(3)
            grid = np.array([(a, b, 100 - a - b) for a in range(101) for b in range(101 - a)]) / 100
            sr = (grid @ mu) / np.sqrt((grid @ c * grid).sum(axis=1))
            self.assertGreaterEqual(w @ mu / np.sqrt(w @ c @ w), sr.max() - 1e-7)
        negative = tangency([-1, 0], np.eye(2))
        self.assertEqual(negative["weights"], [0.5, 0.5])
        self.assertTrue(negative["fallback"])
        with self.assertRaisesRegex(ValueError, "converge"):
            tangency([1.0, 0.5], [[1, 0.99], [0.99, 1]], max_iterations=1)

    def test_bootstrap_seed_permutation_and_windows(self):
        df = returns()
        one = bootstrap_weights(df, seed=12)
        self.assertEqual(one, bootstrap_weights(df, seed=12))
        self.assertEqual(one, bootstrap_weights(df[["C", "B", "A"]], seed=12))
        self.assertNotEqual(one["starts"], bootstrap_weights(df, seed=13)["starts"])
        self.assertEqual(len(one["starts"]), 100)
        self.assertEqual(one["length"], 35)
        self.assertLessEqual(max(one["starts"]) + one["length"], len(df))
        self.assertLessEqual(one["max_residual"], 1e-7)
        self.assertAlmostEqual(sum(one["weights"].values()), 1.0)
        negative = bootstrap_weights(-df.abs(), seed=2)
        self.assertEqual(negative["equal_draws"], 100)

    def test_prior_only_annual_fits_and_proxies(self):
        def run(data):
            return fit_schedule(data, data * 0.5, method="bootstrap", seed=7)

        sample = returns()
        assert_prefix_invariant(run, sample, [12, 50, 101, 177, 270])
        schedule = run(sample)
        first = next(i for i, p in enumerate(schedule) if p["bootstrap"])
        self.assertLess(schedule[first]["fit_end"], sample.index[first])
        self.assertEqual(schedule[first]["observations"], first)
        self.assertEqual(schedule[first]["weights"], schedule[first + 1]["weights"])
        begin = np.flatnonzero(sample.index.year == 2025)[0]
        self.assertEqual(schedule[begin]["fit_end"], sample.index[begin - 1])
        self.assertNotEqual(schedule[first]["weights"], schedule[begin]["weights"])
        self.assertEqual(schedule[0]["source"], "table_54")
        for method in ("equal", "handcrafted"):
            assert_prefix_invariant(lambda d, m=method: fit_schedule(d, d, method=m), sample, [12, 31, 175])

    def test_multiplier_and_proxy_modes(self):
        self.assertAlmostEqual(idm([1 / 3] * 3, np.eye(3)), np.sqrt(3))
        self.assertEqual(idm([0.1] * 10, np.eye(10)), 2.5)
        price = returns(50)
        price["B"] = price.A
        blank = price * 0
        for static, expected in ((True, 1.0), (False, 0.7)):
            h, source = correlation_inputs(blank, price, static=static)
            self.assertEqual(source, "price_proxy")
            self.assertAlmostEqual(h[0, 1], expected)
        h, source = correlation_inputs(blank, blank, industries={"A": "tech", "B": "tech"})
        self.assertEqual(source, "table_54")
        self.assertEqual(h[0, 1], 0.8)
        self.assertEqual(h[1, 2], 0.7)

    def test_subsystems_net_of_costs(self):
        panel = market(returns(40))
        spec = {"forecast": {"rules": [{"type": "no_rule_long"}]}}
        free = subsystem_returns(panel, spec, commission=0, slippage=0)
        net = subsystem_returns(panel, spec, commission=0.005, slippage=0)
        self.assertTrue(net.iloc[0].isna().all())
        self.assertTrue((net.iloc[2] < free.iloc[2]).all())
        assert_prefix_invariant(lambda d: subsystem_returns(market(d), spec), returns(40), [2, 10, 32])
        with patch.object(limits, "MAX_EVALUATIONS", 2000), self.assertRaises(limits.LimitExceeded):
            check_portfolio_work(market(returns(150)), "bootstrap", 1)


class PortfolioAPI(unittest.TestCase):
    def test_inspectable_fit_and_owner_scope(self):
        init_db()
        client = app.test_client()
        with get_session() as db:
            owner, other = [
                {"Authorization": "Bearer " + create_token(register_user(db, name, "secret12"))}
                for name in ("weights@example.com", "weights-other@example.com")
            ]
        wid = client.post("/api/watchlists", json={"symbols": list("ABC")}, headers=owner).json["watchlist"][
            "id"
        ]
        data = {
            "spec": {"forecast": {"rules": [{"type": "no_rule_long"}]}},
            "method": "bootstrap",
            "watchlist_id": wid,
            "seed": 7,
            "source": "yahoo",
            "timeframe": "1d",
        }
        path = "/api/portfolios/preview-weights"
        with patch("src.platform.http.forecast_routes.panel_for_request", return_value=market(returns(130))):
            response = client.post(path, headers=owner, json=data)
            self.assertEqual(response.status_code, 200, response.text)
            fit = response.json["fit"]
            self.assertEqual(list(fit["weights"]), list("ABC"))
            self.assertIn("max_residual", fit["bootstrap"])
            self.assertLess(fit["fit_end"], response.json["as_of"])
            self.assertGreaterEqual(fit["idm"], 1.0)
            self.assertEqual(client.post(path, headers=other, json=data).status_code, 404)
            self.assertEqual(client.post(path, json=data).status_code, 401)
            run = "/api/analytics/runs/" + str(response.json["run_id"])
            self.assertEqual(client.get(run, headers=other).status_code, 404)
            for invalid in ({"method": "unconstrained"}, {"seed": False}, {"symbols": ["A", "B"]}):
                self.assertEqual(client.post(path, headers=owner, json={**data, **invalid}).status_code, 400)

    def test_holdout_lock_limits_weight_preview(self):
        init_db()
        client = app.test_client()
        with get_session() as db:
            owner = {
                "Authorization": "Bearer "
                + create_token(register_user(db, "weights-holdout@example.com", "secret12"))
            }
        dates = pd.bdate_range(end="2025-05-16", periods=620)
        frames = {}
        for i, name in enumerate("ABC"):
            close = 100 + 7 * np.sin(np.arange(len(dates)) * (0.21 + 0.04 * i) + i)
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
        common = {"source": "yahoo", "timeframe": "1d", "lookback": 620, "spec": spec}

        def fetch(adapter, symbol, timeframe="1d", lookback=120, **_options):
            frame = frames[symbol].copy()
            return frame.tail(lookback).reset_index(drop=True) if lookback else frame

        with patch("src.platform.marketdata.yahoo.YahooIndiaAdapter.fetch_ohlcv", fetch):
            locked = client.post(
                "/api/research/walk-forward-v2",
                headers=owner,
                json={**common, "symbol": "A", "train_bars": 252, "folds": 3},
            )
            self.assertEqual(locked.status_code, 200, locked.text)
            self.assertEqual(locked.json["holdout"]["cutoff"], 496)
            self.assertEqual(locked.json["holdout"]["first_date"][:10], "2024-11-26")
            forecast = client.post(
                "/api/forecast/preview", headers=owner, json={**common, "symbol": "A"}
            )
            self.assertEqual(forecast.status_code, 200, forecast.text)
            self.assertEqual(len(forecast.json["history"]), 496)
            self.assertEqual(str(forecast.json["market_data"]["as_of"])[:10], "2024-11-25")
            preview = client.post(
                "/api/portfolios/preview-weights",
                headers=owner,
                json={**common, "symbols": list("ABC"), "method": "bootstrap", "seed": 7},
            )
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertEqual(str(preview.json["as_of"])[:10], "2024-11-25")
            self.assertLessEqual(str(preview.json["fit"]["fit_end"])[:10], "2024-11-25")
            altered = {name: frame.copy() for name, frame in frames.items()}
            holdout = altered["A"].date >= "2024-11-26"
            altered["A"].loc[holdout, ["open", "high", "low", "close"]] *= 4
            frames = altered
            changed = client.post(
                "/api/portfolios/preview-weights",
                headers=owner,
                json={**common, "symbols": list("ABC"), "method": "bootstrap", "seed": 7},
            )
            self.assertEqual(changed.status_code, 200, changed.text)
            self.assertEqual(changed.json["fit"]["weights"], preview.json["fit"]["weights"])
            self.assertEqual(changed.json["fit"]["correlations"], preview.json["fit"]["correlations"])
            self.assertEqual(str(changed.json["as_of"])[:10], "2024-11-25")
