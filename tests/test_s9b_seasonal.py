"""Reversal and continuation baskets decide at prior closes, never inferred month ends."""

import unittest
from unittest.mock import patch

import pandas as pd
from causality import assert_prefix_invariant
from test_s6a_portfolio_weights import market

from src.api_server import app
from src.platform.auth import create_token, register_user
from src.platform.db import get_session, init_db
from src.platform.dsl import validate_spec
from src.platform.library import get_builtin
from src.platform.portfolio.runner import PortfolioSpec, run_portfolio
from src.platform.strategies.seasonal import SEASONAL

HOLIDAYS = ["2024-03-29", "2024-04-01"]


def sample():
    sessions = pd.bdate_range("2023-12-29", "2025-05-05").difference(pd.to_datetime(HOLIDAYS))
    return pd.DataFrame({"A": -0.0004, "B": 0.0004, "C": 0.0001}, index=sessions)


def policy(kind):
    spec = get_builtin("builtin_" + kind)["spec"]
    spec["universe"]["symbols"] = list("ABC")
    return spec


def replay(frame, kind, start=None):
    options = {
        "holidays": HOLIDAYS,
        "instruments": [{"symbol": "A"}, {"symbol": "B"}, {"symbol": "C", "start": start}],
    }
    return run_portfolio(market(frame), PortfolioSpec.parse(policy(kind), options))


class Signals(unittest.TestCase):
    def test_periods_priorities_and_frozen_holdings(self):
        for kind, day, first, last, opening, long in (
            ("january_reversal", "2024-12-31", "2023-12-29", "2024-12-31", "2025-01-01", "A"),
            ("monthly_momentum", "2025-01-31", "2024-01-31", "2024-02-29", "2025-02-03", "B"),
            ("april_reversal", "2025-03-31", "2024-03-28", "2025-03-31", "2025-04-01", "A"),
        ):
            data = sample()
            i = data.index.get_loc(day)
            result = replay(data, kind)
            signal = result.history[i]["seasonal"]
            self.assertEqual(
                (signal["start"], signal["end"], signal["next_session"]), (first, last, opening)
            )
            self.assertEqual(signal["ranks"][0], long)
            self.assertGreater(result.history[i + 1]["positions"][long], 0)
            self.assertFalse(result.history[i + 2]["pending_intent"])
            self.assertEqual(result.history[i + 1]["positions"], result.history[i + 6]["positions"])
            if kind != "monthly_momentum":
                self.assertFalse(any(result.history[-1]["positions"].values()))
            assert_prefix_invariant(lambda f, k=kind: replay(f, k).history, data, [i, i + 1, i + 2])
            before = replay(data, kind, "2025-06-01").history[i]
            changed = replay(data, kind, opening).history[i]
            self.assertEqual(before, changed)

    def test_holidays_missing_endpoints_ties_and_stale_entry(self):
        data = sample()
        tied = replay(data * 0 + 0.0004, "january_reversal")
        signal = tied.history[data.index.get_loc("2024-12-31")]["seasonal"]
        self.assertEqual(signal["ranks"], list("ABC"))
        self.assertEqual(signal["weights"], {"A": 0.5, "C": -0.5})
        missing = data.drop(index=data.loc["2024-02"].index)
        history = replay(missing, "monthly_momentum").history
        self.assertEqual(
            history[missing.index.get_loc("2025-01-31")]["seasonal"]["reason"], "sparse_history"
        )
        stale = replay(data.drop(index="2025-01-01"), "january_reversal")
        self.assertFalse(stale.fills)
        history = replay(data, "april_reversal").history
        holiday = history[data.index.get_loc("2024-03-28")]["seasonal"]
        self.assertEqual(holiday["next_session"], "2024-04-02")
        self.assertEqual(holiday["reason"], "sparse_history")
        invalid = policy("monthly_momentum")
        invalid["execution"]["fill"] = "next_close"
        with self.assertRaises(ValueError):
            validate_spec(invalid)


class API(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        with get_session() as db:
            cls.headers = {
                "Authorization": "Bearer "
                + create_token(register_user(db, "seasons@example.com", "password"))
            }
            cls.other = {
                "Authorization": "Bearer " + create_token(register_user(db, "else@example.com", "password"))
            }

    def test_distinct_trials_reports_and_restart(self):
        client = app.test_client()
        panel = market(sample())
        with patch("src.platform.http.forecast_routes.panel_for_request", return_value=panel):
            for kind in SEASONAL:
                payload = {"spec": policy(kind), "source": "yahoo", "portfolio": {"holidays": HOLIDAYS}}
                result = client.post("/api/backtest/dsl", json=payload, headers=self.headers)
                self.assertEqual(result.status_code, 200, result.text)
                body = result.json
                season = body["seasonal"]
                self.assertEqual(season["hypothesis"], kind)
                self.assertEqual(season["experimental"], kind == "april_reversal")
                self.assertGreater(season["cost_inr"], 0)
                self.assertAlmostEqual(100 * season["net_return"], body["summary"]["total_return_pct"])
                self.assertIn("survivorship", " ".join(body["warnings"]))
                start = client.post("/api/paper/start", json=payload, headers=self.headers)
                self.assertEqual(start.status_code, 200, start.text)
                url = f"/api/paper/{start.json['session']['id']}/step"
                self.assertEqual(client.post(url, json={"bars": 1}, headers=self.other).status_code, 404)
                history = []
                for n in (100, 100, 62, 1, 100, 100):
                    step = client.post(url, headers=self.headers, json={"bars": n})
                    self.assertEqual(step.status_code, 200, step.text)
                    history.extend(
                        p for p in step.json["session"]["equity_curve"] if p["bar_index"] >= len(history)
                    )
                    if len(history) == len(panel.index):
                        break
                self.assertEqual(history, body["portfolio"]["history"])
                denied = client.post(
                    "/api/paper/start", json={**payload, "execution_mode": "live"}, headers=self.headers
                )
                self.assertNotEqual(denied.status_code, 200)
        trials = client.get("/api/research/trials", headers=self.headers).json["trials"]
        self.assertEqual(len({t["family"] for t in trials}), 3)
