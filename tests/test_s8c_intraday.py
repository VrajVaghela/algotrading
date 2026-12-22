"""Open-only decisions, next completed bar, hard exit window and no invented liquidation."""

import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/gap.db")

from causality import assert_prefix_invariant

from src.api_server import app
from src.platform.auth import create_token, register_user
from src.platform.data.panel import load_panel
from src.platform.db import get_session, init_db
from src.platform.dsl import validate_spec
from src.platform.library import get_builtin
from src.platform.nl import compile_natural_language
from src.platform.portfolio.runner import PortfolioSpec, run_portfolio
from src.platform.strategies.mean_reversion import gap_ranks


def bars():
    dates = pd.bdate_range("2024-01-01", periods=93)
    series = []
    for i, day in enumerate(dates):
        price = 80 + 0.3 * i + 0.5 * np.sin(i)
        for j in range(7):
            stamp = day + pd.Timedelta(minutes=555 + j * 60)
            level = price + 0.02 * j + (-1) ** j * 0.5
            series.append([stamp, level, level + 0.2, level - 0.2, level, 10000.0])
    frame = pd.DataFrame(series, columns=["date", "open", "high", "low", "close", "volume"])
    for offset, price in enumerate([106.0, 100.0, 101.0, 101.0, 102.0, 102.0, 102.0]):
        frame.iloc[637 + offset, 1:5] = [price, price + 0.2, price - 0.2, price]
    return frame


def settings(kind="buy_on_gap"):
    spec = get_builtin("builtin_" + kind)["spec"]
    spec["universe"]["symbols"] = ["TCS"]
    spec["constraints"]["allow_short"] = kind == "opening_momentum"
    spec["execution"].update(open_impact=0.0, close_impact=0.0)
    return spec


def market(frame):
    return load_panel(["TCS"], frames={"TCS": frame}, timeframe="60m", lookback=len(frame))


def replay(frame, spec):
    return run_portfolio(market(frame), PortfolioSpec.parse(spec)).history


class Sessions(unittest.TestCase):
    def test_ranks_and_timing(self):
        self.assertEqual(gap_ranks({str(i): -i for i in range(1, 13)}), [str(i) for i in range(12, 2, -1)])
        for kind in ("buy_on_gap", "opening_momentum"):
            spec = settings(kind)
            data = bars()
            history = replay(data, spec)
            opening = history[637]
            self.assertFalse(opening["fills"])
            self.assertTrue(opening["pending_intent"])
            changed = data.copy()
            changed.iloc[637, 2:] = [1.0, 900.0, 900.0, 0.0]
            changed.iloc[638:, 1:] *= 8
            other = replay(changed, spec)[637]
            self.assertEqual(opening["pending_intent"], other["pending_intent"])
            self.assertEqual(opening["detail"], other["detail"])
            entry, exit_ = history[638]["fills"][0], history[641]["fills"][0]
            self.assertLess(entry["decision_date"], entry["date"])
            self.assertEqual(entry["date"][11:16], "11:15")
            self.assertEqual(exit_["date"][11:16], "14:15")
            self.assertEqual(entry["product"], "MIS")
            self.assertIn("brokerage", entry["costs"])
            direction = 1 if kind == "buy_on_gap" else -1
            self.assertAlmostEqual(exit_["trade"]["gross_return"], direction * 0.02)
            assert_prefix_invariant(
                lambda frame, spec=spec: replay(frame, spec), data, [636, 638, 639, 642]
            )

    def test_locked_exit_blocks_all_future_entries(self):
        data = bars()
        data.iloc[641, 1:5] = 102.0
        history = replay(data, settings())
        self.assertTrue(history[641]["alerts"])
        self.assertTrue(history[-1]["positions"]["TCS"])
        self.assertFalse(any(p["fills"] for p in history[641:]))
        missing = replay(bars().drop(index=641), settings())
        self.assertTrue(missing[-1]["alerts"])
        no_entry = bars()
        no_entry.iloc[638, 5] = 0
        self.assertFalse(replay(no_entry, settings())[638]["fills"])
        spec = settings()
        spec["execution"].update(open_impact=0.001, close_impact=0.002)
        result = replay(bars(), spec)
        self.assertAlmostEqual(result[638]["fills"][0]["price"], 100.1)
        self.assertAlmostEqual(result[641]["fills"][0]["price"], 102 * 0.998)

    def test_reject_conflicting_cadence_product_deadline_and_schedule(self):
        for text, kind in [
            ("Buy on gap TCS", "buy_on_gap"),
            ("opening gap momentum TCS", "opening_momentum"),
        ]:
            spec = compile_natural_language(text)["spec"]
            self.assertEqual(spec["forecast"]["rules"][0]["type"], kind)
        with self.assertRaises(ValueError):
            validate_spec({**spec, "universe": {"symbols": ["TCS"], "timeframe": "1d"}})
        for bad in ({"product": "CNC"}, {"deadline": "15:30"}, {"fill": "next_open"}, {"open_impact": -1}):
            with self.assertRaises(ValueError):
                validate_spec({**spec, "execution": {**spec["execution"], **bad}})
        daily = bars().iloc[::7].copy()
        daily["date"] = daily.date.dt.normalize()
        with self.assertRaises(ValueError):
            replay(daily, settings())

    def test_paper_restart_and_guards(self):
        init_db()
        with get_session() as db:
            owner = register_user(db, "intraday@example.com", "secret12")
            headers = {"Authorization": "Bearer " + create_token(owner)}
            other = register_user(db, "intraday-other@example.com", "secret12")
            foreign = {"Authorization": "Bearer " + create_token(other)}
        client = app.test_client()
        with (
            patch("src.platform.http.portfolio_routes.panel_for_request", return_value=market(bars())),
            patch("src.platform.paper.get_broker") as broker,
        ):
            for kind in ("buy_on_gap", "opening_momentum"):
                payload = {"source": "yahoo", "spec": settings(kind), "timeframe": "60m"}
                test = client.post("/api/backtest/dsl", json=payload, headers=headers)
                self.assertEqual(test.status_code, 200, test.text)
                start = client.post("/api/paper/start", json=payload, headers=headers)
                self.assertEqual(start.status_code, 200, start.text)
                url = f"/api/paper/{start.json['session']['id']}/step"
                self.assertEqual(client.post(url, headers=foreign, json={"bars": 1}).status_code, 404)
                self.assertEqual(client.post(url, headers=headers, json={"cron": True}).status_code, 400)
                for n in [100] * 6 + [38, 1, 12]:
                    view = client.post(url, headers=headers, json={"bars": n})
                    self.assertEqual(view.status_code, 200, view.text)
                self.assertEqual(
                    view.json["session"]["equity_curve"], test.json["portfolio"]["history"][-200:]
                )
                self.assertEqual(view.json["session"]["fills"], test.json["fills"][-50:])
            for bad in (
                {"execution_mode": "live"},
                {"timeframe": "1d"},
                {"schedule": "eod"},
                {"cron": True},
            ):
                result = client.post("/api/paper/start", json={**payload, **bad}, headers=headers)
                self.assertNotEqual(result.status_code, 200, bad)
            broker.assert_not_called()
