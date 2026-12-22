"""Only frozen completed sessions can produce daily plans."""

import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import pandas as pd
from causality import assert_prefix_invariant
from test_s5c_forecast_replay import bars, spec

from src.api_server import app
from src.platform import limits, paper
from src.platform.auth import create_token, register_user
from src.platform.data.quality import adjacent, session_hours
from src.platform.db import OpsAlert, OpsRun, get_session, init_db
from src.platform.ops import daily, divergence


class Daily(unittest.TestCase):
    def setUp(self):
        init_db()
        self.db = get_session()
        self.addCleanup(self.db.close)
        self.client = app.test_client()
        self.owner, other = [
            register_user(self.db, f"{uuid4()}@example.com", "password")
            for _ in range(2)
        ]
        self.headers = {"Authorization": "Bearer " + create_token(self.owner)}
        self.other = {"Authorization": "Bearer " + create_token(other)}
        self.frame = bars()
        self.frame.date = pd.bdate_range("2026-12-01", periods=len(self.frame))
        self.meta = {
            "symbol": "ABC",
            "timeframe": "1d",
            "resolved_source": "live",
            "basis": "unadjusted",
        }
        self.clock = self.enterContext(patch.object(daily, "now"))
        self.clock.return_value = pd.Timestamp("2026-12-14 16:00", tz="Asia/Kolkata")
        self.load = self.enterContext(patch("src.platform.routes._frame_for_session"))
        self.load.return_value = self.frame.iloc[:10], self.meta
        self.submit = self.enterContext(
            patch.object(paper, "_submit_live", side_effect=AssertionError)
        )
        self.enterContext(
            patch.dict(os.environ, CRON_SECRET="test-daily", OPS_WEBHOOK_URL="")
        )
        self.row = self.start(9)

    def start(self, n):
        row = paper.start_paper_session(
            self.db, self.owner.id, self.frame, spec(), market_meta=self.meta
        )
        paper.step_paper_session(
            self.db, row, self.frame, bars=n, exhaust_completes=False
        )
        return row

    def post(self, path="daily-run", headers=None, **data):
        return self.client.post(
            "/api/ops/" + path, headers=headers or self.headers, json=data
        )

    def run_plan(self, **fields):
        return self.post(session_id=self.row.id, mode="paper_auto", **fields)

    def test_paper_parity_and_idempotent_resume(self):
        with patch.object(
            daily, "record_steps", side_effect=limits.ProviderUnavailable("deadline")
        ):
            self.assertEqual(self.run_plan().status_code, 503)
        self.db.refresh(self.row)
        self.assertEqual(self.row.bar_index, 10)
        original = self.row.fills_json
        response = self.run_plan()
        self.assertEqual(response.status_code, 200, response.json)
        run = response.json["run"]
        self.assertEqual(run["status"], "complete")
        self.assertEqual(len(run["steps"]), 11)
        self.assertEqual(run["steps"][0]["result"]["cash"], self.row.cash)
        self.load.side_effect = AssertionError
        self.assertEqual(self.run_plan().json["run"], run)
        self.db.refresh(self.row)
        self.assertEqual(self.row.fills_json, original)
        self.assertTrue(divergence.report(self.db, self.row)["matched"])
        self.assertEqual(
            self.db.query(OpsRun).filter_by(user_id=self.owner.id).count(), 1
        )
        self.assertEqual(
            self.db.query(OpsAlert).filter_by(user_id=self.owner.id).count(), 1
        )

    def test_semi_freeze_and_owner(self):
        self.clock.return_value = pd.Timestamp("2026-12-11 16:00", tz="Asia/Kolkata")
        self.load.return_value = self.frame.iloc[:9], self.meta
        with (
            patch.dict(os.environ, OPS_WEBHOOK_URL="https://example.invalid/path"),
            patch("src.platform.ops.alerts.requests.post") as send,
        ):
            plan = self.post(session_id=self.row.id, mode="semi").json["run"]
            self.assertNotIn("ABC", str(send.call_args.kwargs["json"]))
        self.assertEqual(plan["ticket"]["status"], "proposed", plan)
        self.frame.loc[8, "close"] *= 9
        self.assertEqual(
            self.post(session_id=self.row.id, mode="semi").json["run"], plan
        )
        path = f"tickets/{plan['id']}/approve"
        self.assertEqual(self.post(path, self.other).status_code, 404)
        self.assertEqual(self.post(path, quantity=3).status_code, 400)
        self.assertEqual(self.post(path).json["run"]["ticket"]["status"], "approved")
        self.assertEqual(self.post(path.replace("approve", "reject")).status_code, 409)
        self.assertEqual(
            self.client.get(
                f"/api/ops/runs/{plan['id']}", headers=self.other
            ).status_code,
            404,
        )
        alert = self.client.get("/api/ops/alerts", headers=self.headers).json["alerts"][
            0
        ]
        self.assertEqual(
            self.post("alerts", self.other, alert_id=alert["id"]).status_code, 404
        )
        self.assertTrue(
            self.post("alerts", alert_id=alert["id"]).json["alerts"][0]["acknowledged"]
        )
        self.submit.assert_not_called()

    def test_overlapping_claim_and_cron_cursor(self):
        def overlap(_):
            with app.test_client() as second:
                other = second.post(
                    "/api/ops/daily-run",
                    headers=self.headers,
                    json={"session_id": self.row.id, "mode": "paper_auto"},
                )
                self.assertEqual(other.status_code, 409)
            return self.frame.iloc[:10], self.meta

        self.load.side_effect = overlap
        with patch.object(daily, "require_session_storage"):
            self.assertEqual(self.run_plan(scheduled=True).status_code, 200)
            self.assertEqual(daily.scheduled(self.db)["processed"], 0)
        self.load.assert_called_once()

    def test_live_proposal_is_read_only(self):
        from test_s1_5_execution import spec as fixed
        from test_s10c_limits import LIMITS

        from src.platform.portfolio_risk.policies import settings

        settings(self.db, self.owner.id, "account", 0, {"version": 0, "limits": LIMITS})
        with (
            patch.object(paper, "_require_live_session"),
            patch.object(daily, "require_session_storage"),
            patch.object(daily.reconcile, "reconcile", return_value={"matched": True}),
        ):
            row = paper.start_paper_session(
                self.db,
                self.owner.id,
                self.frame.iloc[:9],
                fixed(),
                market_meta={
                    **self.meta,
                    "broker": "kite",
                    "execution_mode": "live",
                    "confirm_live": True,
                },
            )
            original = row.meta_json
            result = self.post(session_id=row.id, mode="semi")
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(
                result.json["run"]["ticket"]["intent"]["decision"]["side"], "BUY"
            )
            self.db.refresh(row)
            self.assertEqual(original, row.meta_json)
            self.submit.assert_not_called()

    def test_calendar_cron_auth_and_sqlite(self):
        self.assertEqual(
            str(adjacent(pd.Timestamp("2026-12-24").date(), 1)), "2026-12-28"
        )
        self.assertIsNotNone(session_hours(pd.Timestamp("2026-02-01").date()))
        path = "/api/ops/cron/daily"
        headers = {"Authorization": "Bearer test-daily"}
        self.assertEqual(self.client.post(path, headers=headers).status_code, 405)
        self.assertEqual(self.client.get(path).status_code, 401)
        with patch.dict(os.environ, CRON_SECRET=""):
            self.assertEqual(self.client.get(path, headers=headers).status_code, 401)
        self.assertEqual(self.client.get(path, headers=headers).status_code, 503)
        with patch("src.platform.http.ops_routes.require_session_storage"):
            response = self.client.get(path, headers=headers)
            self.assertTrue(response.cache_control.no_store)
            self.assertEqual(response.status_code, 200)
        for when in ("2026-12-25 16:00", "2026-12-14 14:00", "2027-01-01 16:00"):
            self.clock.return_value = pd.Timestamp(when, tz="Asia/Kolkata")
            self.assertEqual(self.run_plan().json["skipped"], True)
        self.load.assert_not_called()

    def test_stale_block_and_no_missed_catchup(self):
        self.load.return_value = self.frame.iloc[:9], self.meta
        self.assertEqual(self.run_plan().json["run"]["status"], "blocked")
        self.db.refresh(self.row)
        self.assertEqual(self.row.bar_index, 9)
        self.row = self.start(7)
        self.load.return_value = self.frame.iloc[:10], self.meta
        self.assertEqual(self.run_plan().json["run"]["status"], "blocked")
        self.db.refresh(self.row)
        self.assertEqual(self.row.bar_index, 7)

    def test_prefix(self):
        def history(frame):
            row = paper.start_paper_session(
                self.db, self.owner.id, frame, spec(), market_meta=self.meta
            )
            paper.step_paper_session(
                self.db, row, frame, bars=len(frame), exhaust_completes=False
            )
            return [daily.record_steps(p, "ABC") for p in json.loads(row.equity_json)]

        assert_prefix_invariant(history, self.frame.iloc[:10], [2, 5, 8])
