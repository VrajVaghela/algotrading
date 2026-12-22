"""Directional entries and whole-account cross-sectional rebalance invariants."""

import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from causality import assert_prefix_invariant
from test_s5c_forecast_replay import batch
from test_s6a_portfolio_weights import market, returns

from src.api_server import app
from src.platform.auth import create_token, register_user
from src.platform.db import PaperSession, get_session, init_db
from src.platform.dsl import validate_spec
from src.platform.forecast.engine import basket_target
from src.platform.library import get_builtin
from src.platform.nl import compile_natural_language
from src.platform.paper import start_paper_session, step_paper_session
from src.platform.portfolio.runner import PortfolioSpec, run_portfolio
from src.platform.strategies.mean_reversion import band_signals, reversion, xs_weights


def fixture():
    y = np.array([100.0, 101, 99, 102, 100, 93, 92, 91, 106, 107, 104, 98, 92, 95, 102, 109, 104])
    return pd.DataFrame(
        {
            "date": pd.bdate_range("2025-01-06", periods=len(y)),
            "open": y,
            "close": y,
            "high": y + 1,
            "low": y - 1,
            "volume": 5000.0,
        }
    )


def basket():
    spec = get_builtin("builtin_xs_linear_mr")["spec"]
    spec["universe"]["symbols"] = list("ABC")
    return spec


class Signals(unittest.TestCase):
    def test_direction_expiry_and_overshoot(self):
        close = fixture().close
        raw = reversion(close, {"lookback": 5})
        self.assertAlmostEqual(raw.iloc[5], (close[:5].mean() - 93) / close[:5].std())
        z = [-1.2, -3, 2, 1.4, 0.4, -2, -1.5, -1, -0.8]
        self.assertEqual(band_signals(z, 1, False, [None] * len(z)), [10, 10, 0, -10, -10, 0, 10, 10, 10])
        self.assertEqual(
            band_signals(z, 1, True, [2, 1, 1, 1, 2, 1, 2, 1, 2]), [12, 20, 0, -14, 0, 20, 0, 0, 0]
        )
        self.assertTrue(reversion(pd.Series(np.ones(100)), {"lookback": "half_life"}).isna().all())
        for band in (True, False):

            def run(series, band=band):
                return reversion(
                    series, {"lookback": "half_life", "fit_window": 10, "max_hold": 2}, band=band
                )

            assert_prefix_invariant(run, close, [3, 10, 13, 16])

    def test_signed_weights_and_block_tolerance(self):
        weights = xs_weights({"A": 0.03, "B": 0.01, "C": -0.05})
        self.assertLess(weights["A"], 0)
        self.assertAlmostEqual(sum(weights.values()), 0)
        self.assertAlmostEqual(sum(abs(w) for w in weights.values()), 1)
        self.assertEqual(xs_weights({"A": 0.01, "B": 0.01}), {"A": 0, "B": 0})
        neutral = basket_target(weights, {"A": 100, "B": 101, "C": 102}, 10000)
        self.assertTrue(neutral["accepted"])
        self.assertLessEqual(abs(neutral["residual"]), 102)
        self.assertFalse(basket_target(weights, {"A": 100, "B": 101, "C": 102}, 50)["accepted"])
        self.assertFalse(
            basket_target(
                {**dict.fromkeys("ABCD", 0.125), "E": -0.5}, {**dict.fromkeys("ABCD", 100), "E": 1}, 400
            )["accepted"]
        )

    def test_clock_membership_and_atomic_execution(self):
        data = returns(30)

        def replay(frame, start="2024-05-16"):
            members = [{"symbol": "A"}, {"symbol": "B"}, {"symbol": "C", "start": start}]
            return run_portfolio(
                market(frame), PortfolioSpec.parse(basket(), {"instruments": members})
            ).history

        assert_prefix_invariant(replay, data, [1, 3, 10, 12, 18, 27])
        self.assertEqual(replay(data)[:10], replay(data, "2024-05-28")[:10])
        panel = market(data)
        cfg = PortfolioSpec.parse(basket())
        panel.tradable.iloc[4, 0] = False
        panel.open.iloc[2, 0] = np.nan
        history = run_portfolio(panel, cfg).history
        self.assertFalse(history[2]["fills"])
        self.assertNotIn("A", history[4]["pending_intent"])
        self.assertEqual(history[4]["detail"]["A"]["weight"], 0)
        self.assertIsNone(history[5]["detail"]["A"]["return"])
        self.assertTrue(any(row["fills"] for row in history))
        for point in history:
            p = point["positions"].values()
            self.assertTrue(not any(p) or min(p) < 0 < max(p))
        panel.open.iloc[2] = panel.close.iloc[1].to_numpy()
        before = run_portfolio(panel, cfg).history[2]["fills"]
        self.assertTrue(before)
        panel.close.iloc[2, 0] = 500
        self.assertEqual(run_portfolio(panel, cfg).history[2]["fills"], before)


class Parity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        with get_session() as db:
            owner = register_user(db, "mean-reversion@example.com", "secret12")
            cls.uid = owner.id
            cls.headers = {"Authorization": "Bearer " + create_token(owner)}

    def test_single_restart_and_templates(self):
        frame = fixture()
        for kind, prompt in (
            ("zscore_mr", "linear mean reversion TCS"),
            ("bollinger_mr", "Bollinger mean reversion TCS"),
        ):
            spec = compile_natural_language(prompt)["spec"]
            rule = spec["forecast"]["rules"][0]
            self.assertEqual(rule["type"], kind)
            rule["params"] = {"lookback": 5, "max_hold": 2}
            result = batch(frame, spec)
            self.assertTrue(result.fills)
            with get_session() as db:
                sid = start_paper_session(
                    db,
                    self.uid,
                    frame,
                    spec,
                    initial_capital=1e6,
                    slippage=0,
                    market_meta={"dataset_timeframe": "1d"},
                ).id
            for n in (6, 1, 10):
                with get_session() as db:
                    view = step_paper_session(db, db.get(PaperSession, sid), frame, bars=n)
            self.assertEqual(view["fills"], result.fills)
            assert_prefix_invariant(
                lambda f, spec=spec: batch(f, spec).equity_curve.to_dict("records"), frame, [3, 6, 7, 10, 14]
            )

    def test_basket_api_and_rejections(self):
        spec = compile_natural_language("cross-sectional mean reversion TCS INFY RELIANCE")["spec"]
        self.assertEqual(spec["forecast"]["rules"][0]["type"], "xs_linear_mr")
        for bad in (
            {**spec, "constraints": {"allow_short": False}},
            {**spec, "forecast": {"rules": [{"type": "xs_linear_mr"}, {"type": "ewmac"}]}},
        ):
            with self.assertRaises(ValueError):
                validate_spec(bad)
        payload = {"spec": basket(), "source": "yahoo"}
        client = app.test_client()
        with (
            patch("src.platform.http.forecast_routes.panel_for_request", return_value=market(returns(25))),
            patch("src.platform.paper.get_broker") as broker,
        ):
            test = client.post("/api/backtest/dsl", json=payload, headers=self.headers)
            self.assertEqual(test.status_code, 200, test.text)
            self.assertTrue(test.json["fills"])
            start = client.post("/api/paper/start", json=payload, headers=self.headers)
            self.assertEqual(start.status_code, 200, start.text)
            url = f"/api/paper/{start.json['session']['id']}/step"
            for n in (2, 1, 22):
                view = client.post(url, headers=self.headers, json={"bars": n})
                self.assertEqual(view.status_code, 200, view.text)
            self.assertEqual(view.json["session"]["equity_curve"], test.json["portfolio"]["history"])
            self.assertNotEqual(
                client.post(
                    "/api/paper/start", headers=self.headers, json={**payload, "execution_mode": "live"}
                ).status_code,
                200,
            )
            broker.assert_not_called()
