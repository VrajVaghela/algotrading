"""Multi-asset execution invariants, known session calendar and leased paper parity."""

import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from causality import assert_prefix_invariant
from test_s6a_portfolio_weights import market

from src.api_server import app
from src.platform.auth import create_token, register_user
from src.platform.db import get_session, init_db
from src.platform.portfolio.checks import feasibility
from src.platform.portfolio.runner import PortfolioSpec, run_portfolio


def sample(n=18):
    return pd.DataFrame(
        np.random.default_rng(23).normal(0.001, 0.004, (n, 5)),
        columns=list("ABCDE"),
        index=pd.bdate_range("2025-01-06", periods=n),
    )


def config(**options):
    return {
        "spec": {
            "forecast": {"rules": [{"type": "no_rule_long"}]},
            "universe": {"symbols": list("ABCDE"), "timeframe": "1d"},
            "execution": {"cost_preset": "india_cnc", "inertia": 0},
        },
        "portfolio": {"method": "equal", "idm": 1, **options},
        "initial_capital": 25000,
        "source": "yahoo",
        "timeframe": "1d",
    }


def replay(data, **options):
    return run_portfolio(market(data), PortfolioSpec.parse(**config(**options)))


class SharedBook(unittest.TestCase):
    def test_size_and_speed(self):
        args = {"icv": 50, "weight": 0.1, "idm": 1.5, "target": 0.2, "cost_sr": 0.002, "capital": 60000}
        dynamic = feasibility(**args)
        self.assertAlmostEqual(dynamic["minimum_capital"], 53333.33333, places=4)
        self.assertAlmostEqual(dynamic["max_round_trips"], 66.66667, places=4)
        static = feasibility(**args, preset="asset_allocator")
        self.assertAlmostEqual(static["minimum_capital"], 106666.66667, places=4)
        self.assertEqual(static["max_round_trips"], 40)
        self.assertTrue(feasibility(**{**args, "weight": 0})["warnings"])
        self.assertTrue(feasibility(**{**args, "cost_sr": 0.011}, preset="semi_auto")["warnings"])

    def test_shared_cash_permutation_and_attribution(self):
        data = sample() * 3
        result = replay(data)
        self.assertEqual(result.history, replay(data[data.columns[::-1]]).history)
        self.assertTrue(result.fills)
        self.assertTrue(result.trades)
        self.assertTrue(any({f["action"] for f in p["fills"]} == {"SELL", "BUY"} for p in result.history))
        constrained = replay(sample())
        self.assertLess(constrained.history[1]["decision_scale"], 1)
        for point in result.history:
            self.assertGreaterEqual(point["cash"], 0)
            self.assertAlmostEqual(
                point["equity"],
                point["cash"] + sum(qty * point["marks"][s] for s, qty in point["positions"].items() if qty),
            )
            self.assertAlmostEqual(
                point["equity"] - 25000, sum(x["pnl"] for x in point["attribution"].values())
            )
            self.assertAlmostEqual(
                sum(a["cost"] for a in point["attribution"].values()),
                sum(sum(f["costs"].values()) for f in result.fills if f["bar_index"] <= point["bar_index"]),
            )
            sides = [f["action"] for f in point["fills"]]
            self.assertEqual(sides, sorted(sides, reverse=True))
        self.assertEqual({f["symbol"] for f in constrained.history[2]["fills"]}, set("ABCDE"))

    def test_dynamic_fits_and_drawdown_liquidation(self):
        payload = config(idm="auto", method="handcrafted")
        payload["spec"]["execution"]["fill"] = "next_close"
        payload["spec"]["constraints"] = {"max_drawdown_pct": 0.01}

        def history(data):
            return run_portfolio(market(data), PortfolioSpec.parse(**payload)).history

        data = sample(10)
        assert_prefix_invariant(history, data, [2, 3, 6])
        points = history(data)
        self.assertTrue(points[2]["halted"])
        self.assertTrue(all(not any(p["positions"].values()) for p in points[3:]))

    def test_prefix_weekly_holiday_and_eligibility(self):
        frame = sample(12).drop(pd.Timestamp("2025-01-10"))
        for preset in ("asset_allocator", "dynamic"):

            def history(d, p=preset):
                return replay(d, preset=p, holidays=["2025-01-10"]).history

            assert_prefix_invariant(history, frame, [2, 4, 5, 9])
        weekly = replay(frame, preset="asset_allocator", holidays=["2025-01-10"])
        self.assertEqual(
            [p["date"][:10] for p in weekly.history if p["review"]], ["2025-01-09", "2025-01-17"]
        )
        self.assertEqual(weekly.fills[0]["date"][:10], "2025-01-13")
        self.assertTrue(all(p["gross_exposure"] <= 1 + 1e-9 for p in weekly.history))
        dated = replay(
            frame, instruments=[{"symbol": s, "start": "2025-01-13" if s == "B" else None} for s in "ABCDE"]
        )
        self.assertTrue(all(not p["positions"]["B"] for p in dated.history[:5]))

    def test_missing_open_waits_and_cannot_see_close(self):
        frame = sample()
        panel = market(frame)
        spec = PortfolioSpec.parse(**config())
        original = run_portfolio(panel, spec)
        panel.close.iloc[2, 0] = 1
        panel.tradable.iloc[2, 0] = False
        changed = run_portfolio(panel, spec)
        self.assertEqual(original.history[2]["fills"], changed.history[2]["fills"])
        panel.open.iloc[2, 0] = np.nan
        missing = run_portfolio(panel, spec)
        self.assertEqual(missing.history[2]["positions"]["A"], 0)
        self.assertIn("A", missing.history[2]["pending_intent"])
        self.assertTrue(missing.history[3]["positions"]["A"])


class PortfolioHTTP(unittest.TestCase):
    def test_backtest_resume_and_isolation(self):
        init_db()
        client = app.test_client()
        with get_session() as db:
            owner, other = [
                {"Authorization": "Bearer " + create_token(register_user(db, name, "secret12"))}
                for name in ("panel-run@example.com", "panel-run-other@example.com")
            ]
        payload = config()
        with (
            patch("src.platform.http.forecast_routes.panel_for_request", return_value=market(sample())),
            patch("src.platform.paper.get_broker") as broker,
        ):
            response = client.post("/api/backtest/dsl", json=payload, headers=owner)
            self.assertEqual(response.status_code, 200, response.text)
            history = response.json["portfolio"]["history"]
            start = client.post("/api/paper/start", json=payload, headers=owner)
            self.assertEqual(start.status_code, 200, start.text)
            path = f"/api/paper/{start.json['session']['id']}/step"
            self.assertEqual(client.post(path, headers=other, json={}).status_code, 404)
            for n in (2, 1, 15):
                response = client.post(path, headers=owner, json={"bars": n})
                self.assertEqual(response.status_code, 200, response.text)
                session = response.json["session"]
                self.assertEqual(session["equity_curve"], history[: session["bar_index"]])
                self.assertNotIn("engine_state", session["market_data"])
            self.assertEqual(session["status"], "completed")
            self.assertNotEqual(
                client.post(
                    "/api/paper/start", headers=owner, json={**payload, "execution_mode": "live"}
                ).status_code,
                200,
            )
            broker.assert_not_called()
            for opt in ({"idm": 10}, {"holidays": ["invalid"]}, {"weights": {"A": 2}}, {"preset": "bad"}):
                self.assertEqual(client.post("/api/backtest/dsl", json=config(**opt)).status_code, 400)

    def test_holdout_lock_rejects_revised_full_range_backtest(self):
        init_db()
        client = app.test_client()
        with get_session() as db:
            owner = {
                "Authorization": "Bearer "
                + create_token(register_user(db, "portfolio-holdout@example.com", "secret12"))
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
        payload = {
            **config(),
            "spec": {**config()["spec"], "universe": {"symbols": list("ABC"), "timeframe": "1d"}},
            "lookback": 620,
        }

        def fetch(adapter, symbol, timeframe="1d", lookback=120, start=None, end=None, **_options):
            frame = frames[symbol].copy()
            if start is not None:
                frame = frame.loc[frame.date >= pd.Timestamp(start)]
            if end is not None:
                frame = frame.loc[frame.date <= pd.Timestamp(end)]
            return (frame.tail(lookback) if lookback else frame).reset_index(drop=True)

        with patch("src.platform.marketdata.yahoo.YahooIndiaAdapter.fetch_ohlcv", fetch):
            locked = client.post(
                "/api/research/walk-forward-v2",
                headers=owner,
                json={**common, "symbol": "A", "train_bars": 252, "folds": 3},
            )
            self.assertEqual(locked.status_code, 200, locked.text)
            self.assertEqual(locked.json["holdout"]["cutoff"], 496)
            self.assertEqual(locked.json["holdout"]["first_date"][:10], "2024-11-26")
            blocked = client.post("/api/backtest/dsl", headers=owner, json=payload)
            self.assertEqual(blocked.status_code, 400, blocked.json.get("error"))
            self.assertIn("holdout", blocked.json["error"].lower())
            development = client.post(
                "/api/backtest/dsl", headers=owner, json={**payload, "end": "2024-11-25"}
            )
            self.assertEqual(development.status_code, 200, development.json.get("error"))
            history = development.json["portfolio"]["history"]
            self.assertEqual(history[-1]["date"][:10], "2024-11-25")
            bars = len(history)
            altered = {name: frame.copy() for name, frame in frames.items()}
            holdout = altered["A"].date >= "2024-11-26"
            altered["A"].loc[holdout, ["open", "high", "low", "close"]] *= 4
            frames = altered
            still_blocked = client.post("/api/backtest/dsl", headers=owner, json=payload)
            self.assertEqual(still_blocked.status_code, 400, still_blocked.json.get("error"))
            self.assertIn("holdout", still_blocked.json["error"].lower())
            replayed = client.post(
                "/api/backtest/dsl", headers=owner, json={**payload, "end": "2024-11-25"}
            )
            self.assertEqual(replayed.status_code, 200, replayed.json.get("error"))
            self.assertEqual(len(replayed.json["portfolio"]["history"]), bars)
            self.assertEqual(replayed.json["portfolio"]["history"][-1]["date"][:10], "2024-11-25")
            self.assertEqual(replayed.json["portfolio"]["history"], history)
