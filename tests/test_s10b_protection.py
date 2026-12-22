"""Advisor endpoints, path dependence, and actual-entry protection after restart."""

import json
import unittest
from unittest.mock import patch

import pandas as pd
from causality import assert_prefix_invariant
from test_s5c_forecast_replay import bars, batch, spec

from src.api_server import app
from src.platform.auth import create_token, register_user
from src.platform.db import PaperSession, ResearchRun, get_session, init_db
from src.platform.dsl import validate_spec
from src.platform.paper import start_paper_session, step_paper_session
from src.platform.portfolio_risk.advisor import advice
from src.platform.portfolio_risk.cppi import allocation, preview
from src.platform.portfolio_risk.stops import trail


def vix(date, value=12, time="14:00"):
    return {"date": date, "published_at": f"{date}T{time}:00+05:30", "value": value}


def policy(rows, action="flat", age=31):
    return {"vix": {"threshold": 18, "action": action, "max_age_days": age, "observations": rows}}


class Scenarios(unittest.TestCase):
    def test_tables_adjustments_and_cap(self):
        for profile, skew, ratios, expected in (
            ("systematic", False, [0.25, 0.4, 0.5, 0.75, 1, 2], [12, 20, 25, 37, 50, 50]),
            ("systematic", True, [0.25, 0.4, 0.5, 0.75, 1], [6, 10, 12, 19, 25]),
            ("allocator", False, [0.2, 0.3, 0.4, 0.5], [10, 15, 20, 20]),
            ("semi_auto", False, [0.2, 0.3, 0.4, 0.5], [10, 15, 20, 25]),
            ("semi_auto", True, [0.2, 0.3, 0.4, 0.5], [5, 7, 10, 12]),
        ):
            for sr, pct in zip(ratios, expected):
                self.assertEqual(advice(sr, profile, skew)["target"], pct / 100)
        self.assertEqual(advice(-1)["target"], 0)
        self.assertEqual(advice(0.125)["target"], 0.06)
        result = advice(0.45, personal_cap=0.1)
        self.assertAlmostEqual(result["table_target"], 0.225)
        self.assertEqual(result["target"], 0.1)
        self.assertEqual(result["turnover"][4], 8)
        self.assertIn("Personal cap", result["adjustments"][-1])

    def test_floor_peak_leverage_and_gap(self):
        self.assertEqual(allocation(90, 100)["exposure"], 30)
        self.assertEqual(allocation(90, 100, leverage=0.1)["exposure"], 9)
        self.assertEqual(allocation(90, 100, multiplier=0)["exposure"], 0)
        result = preview([0.1, -0.5, 0.5])
        self.assertEqual(result["history"][1]["peak"], 106)
        self.assertAlmostEqual(result["history"][1]["floor"], 84.8)
        self.assertTrue(result["final"]["breached"])
        self.assertEqual(result["final"]["exposure"], 0)
        self.assertEqual(result["history"][-1], result["final"])
        assert_prefix_invariant(lambda x: preview(x)["history"], [0.1, -0.2, 0.2, -0.5, 0.1], [1, 2, 4])

    def test_symmetric_stop_and_strict_volatility_deadband(self):
        for direction in (1, -1):
            first = trail(None, direction, 105, 95, 100, 2.0)
            self.assertEqual(first["level"], 100 - 3 * direction)
            for value in (1.5, 2.5):
                self.assertEqual(trail(first, direction, 105, 95, 100, value), first)
            wide = trail(first, direction, 105, 95, 100, 2.501)
            self.assertEqual(wide["sigma"], 2.501)
            self.assertEqual(wide["level"], first["level"])
            tight = trail(wide, direction, 105, 95, 100, 1.0)
            self.assertTrue(tight["hit"])
            self.assertEqual(tight["level"], 100 + direction)

    def test_publication_and_execution_time_gate(self):
        frame = bars()

        def simulate(rows, action="flat", age=31):
            return batch(frame, spec(protection=policy(rows, action, age)), 0)

        self.assertFalse(simulate([]).fills)
        normal = vix("2025-01-01")
        self.assertFalse(simulate([normal], age=1).fills)  # fresh decision, stale next open
        delayed = vix("2025-01-02", 20, "16:00")
        result = simulate([normal, delayed])
        self.assertEqual(result.equity_curve.detail.iat[1]["target"], 10000)
        self.assertFalse(result.fills)
        self.assertEqual(result.equity_curve.detail.iat[2]["reason"], "vix_flat")
        self.assertEqual(simulate([normal, delayed], "half").fills[0]["bar_index"], 3)
        self.assertEqual(simulate([vix("2025-01-01", 20)], "half").fills[0]["quantity"], 5000)

    def test_future_high_return_and_publication_perturbation(self):
        frame = bars()
        frame["published"] = frame.date + pd.Timedelta(hours=15)
        frame["indicator"] = [12, 12, 12, 12, 20, 20, 12, 12, 13, 14, 18, 15]

        def records(data):
            rows = [
                {
                    "date": str(row.date.date()),
                    "published_at": row.published.tz_localize("Asia/Kolkata").isoformat(),
                    "value": int(row.indicator),
                }
                for row in data.itertuples()
            ]
            protection = {**policy(rows), "cppi": {}, "trail": {}}
            result = batch(data, spec(protection=protection))
            history = result.equity_curve.to_dict("records")
            for i, point in enumerate(history):
                point["fills"] = [f for f in result.fills if f["bar_index"] == i]
            return history

        assert_prefix_invariant(records, frame, [1, 2, 3, 4, 6, 9])


class Session(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        with get_session() as db:
            user = register_user(db, "protect@example.com", "password")
            cls.uid = user.id
            cls.headers = {"Authorization": "Bearer " + create_token(user)}
            cls.other = {
                "Authorization": "Bearer "
                + create_token(register_user(db, "other-protect@example.com", "password"))
            }
            run = ResearchRun(
                user_id=user.id,
                kind="significance",
                spec_hash="a" * 64,
                params_json="{}",
                result_json=json.dumps({"shrinkage": {"single_is": {"factor": 0.25, "annual_sr": 0.4}}}),
            )
            db.add(run)
            db.commit()
            cls.run_id = run.id

    def test_reference_owner_and_validation(self):
        client = app.test_client()
        url = "/api/risk/vol-target-advice"
        body = {"significance_id": self.run_id}
        self.assertEqual(client.post(url, json=body).status_code, 401)
        self.assertEqual(client.post(url, json=body, headers=self.other).status_code, 404)
        result = client.post(url, json=body, headers=self.headers)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json["target"], 0.20)
        self.assertIn("0.25", result.json["adjustments"][0])
        self.assertEqual(client.post(url, json={"expected_sr": 0.3, "personal_cap": 10}).status_code, 400)
        url = "/api/risk/cppi-preview"
        result = client.post(url, json={"returns": [-0.5]}, headers=self.headers)
        self.assertTrue(result.json["final"]["breached"])
        self.assertEqual(
            client.get(f"/api/analytics/runs/{result.json['run_id']}", headers=self.other).status_code, 404
        )
        self.assertEqual(client.post(url, json={"returns": [-0.1], "multiplier": -1}).status_code, 400)

    def test_restart_and_loss_modes(self):
        frame = bars()
        for mode, fill in (("loss_only", "next_open"), ("compounding", "next_close")):
            protection = {**policy([vix("2025-01-01")]), "cppi": {}, "trail": {}}
            config = spec(mode, fill, protection=protection)
            result = batch(frame, config)
            start = result.equity_curve.detail.iat[2]["protection"]["stop"]
            self.assertEqual(start["extreme"], 103 if fill == "next_close" else 104)
            self.assertEqual(result.equity_curve.detail.iat[3]["reason"], "vol_stop")
            self.assertLess(result.equity_curve.detail.iat[3]["capital"], 1e6)
            stop = next(f for f in result.fills if f["reason"] == "vol_stop")
            self.assertEqual(stop["bar_index"], 4)
            with get_session() as db:
                sid = start_paper_session(
                    db,
                    self.uid,
                    frame,
                    config,
                    initial_capital=1e6,
                    slippage=0,
                    market_meta={"dataset_timeframe": "1d"},
                ).id
            for i, point in enumerate(result.equity_curve.to_dict("records")):
                with get_session() as db:
                    session = db.get(PaperSession, sid)
                    view = step_paper_session(
                        db, session, frame.iloc[i : i + 1], bars=1, exhaust_completes=False
                    )
                    self.assertEqual(
                        session.meta()["engine_state"]["protection"], point["detail"]["protection"]
                    )
                    self.assertEqual(view["equity_curve"][-1]["detail"], point["detail"])
                    self.assertEqual(view["pending_intent"], point["pending_intent"])
                    self.assertAlmostEqual(view["cash"], point["cash"])
                    self.assertAlmostEqual(view["equity"], point["equity"])
            self.assertEqual(view["fills"], result.fills)

    def test_bad_combinations_refused_before_broker(self):
        for invalid in (
            {"cppi": {"multiplier": -1}},
            {"trail": {"x": 0}},
            policy([vix("2025-01-03"), vix("2025-01-01")]),
        ):
            with self.assertRaises(ValueError):
                validate_spec(spec(protection=invalid))
        with self.assertRaises(ValueError):
            validate_spec(spec(protection={"cppi": {}}, universe={"symbols": ["A", "B"]}))
        with get_session() as db, patch("src.platform.paper.get_broker") as broker:
            with self.assertRaisesRegex(ValueError, "v1"):
                start_paper_session(
                    db,
                    self.uid,
                    bars(),
                    spec(protection={"trail": {}}),
                    market_meta={"source": "live", "execution_mode": "live", "symbol": "ABC"},
                )
            broker.assert_not_called()
