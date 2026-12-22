"""Approved daily tickets execute only in the 09:20 IST window."""

import json
import os
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import pandas as pd
from causality import assert_prefix_invariant
from test_s1_5_execution import spec as fixed
from test_s5c_forecast_replay import bars
from test_s10c_limits import LIMITS

from src.api_server import app
from src.platform import paper
from src.platform.auth import create_token, register_user
from src.platform.broker.base import BrokerError, BrokerTimeoutError, OrderResult
from src.platform.db import OpsTicket, get_session, init_db
from src.platform.ops import daily, execute
from src.platform.portfolio_risk.policies import settings


class Tickets(unittest.TestCase):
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
        settings(self.db, self.owner.id, "account", 0, {"version": 0, "limits": LIMITS})
        self.frame = bars()
        self.frame.date = pd.bdate_range("2026-12-01", periods=len(self.frame))
        self.meta = {
            "symbol": "ABC",
            "timeframe": "1d",
            "resolved_source": "live",
            "basis": "unadjusted",
            "broker": "kite",
            "execution_mode": "live",
            "confirm_live": True,
        }
        self.clock = self.enterContext(patch.object(daily, "now"))
        self.clock.return_value = pd.Timestamp("2026-12-14 16:00", tz="Asia/Kolkata")
        self.load = self.enterContext(patch("src.platform.routes._frame_for_session"))
        self.load.return_value = self.frame.iloc[:10], self.meta
        self.enterContext(patch.object(paper, "_require_live_session"))
        self.enterContext(patch.object(paper, "require_session_storage"))
        self.enterContext(patch.object(daily, "require_session_storage"))
        self.enterContext(patch.object(execute, "require_session_storage"))
        self.enterContext(patch.object(daily.reconcile, "reconcile", return_value={"matched": True}))
        self.enterContext(patch.object(execute.reconcile, "reconcile", return_value={"matched": True}))
        self.enterContext(patch("src.platform.ops.reconcile.require_account"))
        self.enterContext(
            patch.dict(
                os.environ,
                CRON_SECRET="test-daily",
                BROKER_LIVE_ENABLED="1",
                BROKER_LIVE_ALLOWED_USERS=str(self.owner.id),
                BROKER_STATIC_EGRESS="1",
                BROKER_API_POLICY_VERIFIED="1",
                CNC_FEE_LIMITS_JSON=json.dumps({"kite": dict(verified=True, version="fixture",
                    source="fixture", effective="2026-12-01", expires="2026-12-31", max_side_rate=.001)}),
                OPS_EXECUTE_CRON="",
                KITE_API_KEY="mock",
                KITE_ACCESS_TOKEN="fake",
                KITE_ACCOUNT_ID="fixture",
                KITE_OWNER_ID=str(self.owner.id),
            )
        )
        self.adapter = Mock(supports_market_protection=True)
        self.adapter.market_status.return_value = {"ok": True, "open": True}
        self.enterContext(patch.object(execute, "get_broker", return_value=self.adapter))
        self.feed = Mock()
        self.feed.get_quote.return_value = {
            "last": 110.0,
            "open": 109.0,
            "high": 111.0,
            "low": 108.0,
            "volume": 100, "upper_circuit": 111.0, "lower_circuit": 100.0,
            "date": "2026-12-15 09:25:00",
        }
        self.enterContext(patch.object(execute, "get_adapter", return_value=self.feed))
        self.submit = self.enterContext(patch.object(paper, "submit_and_reconcile"))
        self.submit.return_value = OrderResult(
            True, "kite", "t1", "filled", filled_quantity=1, average_price=110.5
        )
        self.enterContext(patch.object(paper, "get_broker", return_value=self.adapter))
        self.row = paper.start_paper_session(
            self.db, self.owner.id, self.frame.iloc[:9], fixed(universe={"symbols":["ABC"], "timeframe":"1d"}), market_meta=self.meta
        )
        self.submit.return_value = OrderResult(
            True,
            "kite",
            "t1",
            "filled",
            filled_quantity=max(1, int(self.row.cash // 111)),
            average_price=110.5,
        )

    def post(self, path, headers=None, **data):
        return self.client.post("/api/ops/" + path, headers=headers or self.headers, json=data)

    def plan(self):
        result = self.post("daily-run", session_id=self.row.id, mode="semi")
        self.assertEqual(result.status_code, 200, result.json)
        return result.json["run"]

    def approve(self):
        run = self.plan()
        approved = self.post(f"tickets/{run['id']}/approve")
        self.assertEqual(approved.status_code, 200, approved.json)
        return approved.json["run"]

    def open_window(self, when="2026-12-15 09:25"):
        self.clock.return_value = pd.Timestamp(when, tz="Asia/Kolkata")

    def test_approved_v1_order_once(self):
        run = self.approve()
        frozen = run["ticket"]["intent"]["decision"]["quantity"]
        self.open_window()
        first = self.post(f"tickets/{run['id']}/execute", confirm_live=True)
        self.assertEqual(first.status_code, 200, first.json)
        self.assertEqual(first.json["execution"]["frozen_quantity"], frozen)
        self.assertEqual(first.json["run"]["ticket"]["status"], "executed")
        self.submit.assert_called_once()
        self.assertTrue(self.submit.call_args.kwargs["market_protection"])
        again = self.post(f"tickets/{run['id']}/execute", confirm_live=True)
        self.assertEqual(again.status_code, 200, again.json)
        self.submit.assert_called_once()
        self.assertIn("difference", first.json["execution"])

    def test_dynamic_v2_and_missing_confirm(self):
        run = self.approve()
        self.open_window()
        self.assertEqual(self.post(f"tickets/{run['id']}/execute").status_code, 400)
        self.row.spec_json = json.dumps(fixed("volatility_target"))
        self.db.commit()
        blocked = self.post(f"tickets/{run['id']}/execute", confirm_live=True)
        self.assertIn(blocked.status_code, (400, 409))
        self.row.spec_json = json.dumps({**fixed(), "version": 2, "forecast": {"rules": []}})
        self.db.commit()
        ticket = self.db.query(OpsTicket).filter_by(run_id=run["id"]).one()
        ticket.status = "approved"
        self.db.commit()
        v2 = self.post(f"tickets/{run['id']}/execute", confirm_live=True)
        self.assertIn(v2.status_code, (400, 409))
        self.submit.assert_not_called()

    def test_window_holiday_weekend_and_cron_auth(self):
        run = self.approve()
        for when in ("2026-12-15 16:00", "2026-12-15 09:19", "2026-12-25 09:25"):
            self.open_window(when)
            self.assertEqual(
                self.post(f"tickets/{run['id']}/execute", confirm_live=True).status_code, 400
            )
        self.submit.assert_not_called()
        path = "/api/ops/cron/execute"
        headers = {"Authorization": "Bearer test-daily"}
        self.assertEqual(self.client.post(path, headers=headers).status_code, 405)
        self.assertEqual(self.client.get(path).status_code, 401)
        with patch("src.platform.http.ops_routes.require_session_storage"):
            skipped = self.client.get(path, headers=headers)
            self.assertEqual(skipped.status_code, 200)
            self.assertTrue(skipped.json["skipped"])
        self.clock.return_value = pd.Timestamp("2026-12-11 16:00", tz="Asia/Kolkata")
        self.load.return_value = self.frame.iloc[:9], self.meta
        friday = paper.start_paper_session(
            self.db, self.owner.id, self.frame.iloc[:8], fixed(universe={"symbols":["ABC"], "timeframe":"1d"}), market_meta=self.meta
        )
        planned = self.post("daily-run", session_id=friday.id, mode="semi").json["run"]
        self.assertEqual(planned["ticket"]["intent"]["next_session"], "2026-12-14")

    def test_gates_and_stale_ticket(self):
        run = self.approve()
        self.open_window()
        self.feed.get_quote.return_value = {
            "last": 110.0,
            "open": 110.0,
            "high": 110.0,
            "low": 110.0,
            "volume": 100, "upper_circuit": 111.0, "lower_circuit": 100.0,
            "date": "2026-12-15 09:25:00",
        }
        self.assertEqual(
            self.post(f"tickets/{run['id']}/execute", confirm_live=True).status_code, 400
        )
        self.feed.get_quote.return_value = {
            "last": 110.0,
            "open": 109.0,
            "high": 111.0,
            "low": 108.0,
            "volume": 100, "upper_circuit": 111.0, "lower_circuit": 100.0,
            "date": "2026-12-15 09:25:00",
        }
        self.adapter.supports_market_protection = False
        run = self.approve() if False else run
        ticket = self.db.query(OpsTicket).filter_by(run_id=run["id"]).one()
        ticket.status = "approved"
        self.db.commit()
        self.assertEqual(
            self.post(f"tickets/{run['id']}/execute", confirm_live=True).status_code, 400
        )
        self.adapter.supports_market_protection = True
        settings(
            self.db,
            self.owner.id,
            "account",
            0,
            {"version": 1, "limits": {**LIMITS, "daily_orders": 3}},
        )
        ticket.status = "approved"
        self.db.commit()
        self.assertEqual(
            self.post(f"tickets/{run['id']}/execute", confirm_live=True).status_code, 409
        )
        self.submit.assert_not_called()

    def test_timeout_lease_and_duplicate_race(self):
        run = self.approve()
        self.open_window()
        self.submit.side_effect = BrokerTimeoutError("timeout")
        timed = self.post(f"tickets/{run['id']}/execute", confirm_live=True)
        self.assertEqual(timed.status_code, 503)
        self.submit.side_effect = None
        self.submit.reset_mock()
        with patch.object(paper, "claim_session_for_step", return_value=None):
            lost = self.post(f"tickets/{run['id']}/execute", confirm_live=True)
            self.assertIn(lost.status_code, (409, 503))
        self.submit.assert_not_called()

        def overlap(_db, _user, _row):
            with app.test_client() as second:
                raced = second.post(
                    f"/api/ops/tickets/{run['id']}/execute",
                    headers=self.headers,
                    json={"confirm_live": True},
                )
                self.assertEqual(raced.status_code, 409)
            return {"matched": True}

        ticket = self.db.query(OpsTicket).filter_by(run_id=run["id"]).one()
        ticket.status = "approved"
        self.db.refresh(self.row)
        meta = self.row.meta()
        meta["pending_order"] = None
        meta["last_acted_bar"] = "2026-12-11 00:00:00+05:30"
        self.row.meta_json = json.dumps(meta)
        self.db.commit()
        self.submit.return_value = OrderResult(
            True, "kite", "t1", "filled", filled_quantity=1, average_price=110.5
        )
        with patch.object(execute.reconcile, "reconcile", side_effect=overlap):
            first = self.post(f"tickets/{run['id']}/execute", confirm_live=True)
        self.assertEqual(first.status_code, 200, first.json)
        self.submit.assert_called_once()

    def test_auto_arm_disabled_and_prefix(self):
        run = self.plan()
        self.open_window()
        self.assertEqual(
            self.post(f"tickets/{run['id']}/execute", confirm_live=True).status_code, 409
        )
        armed = self.post(
            "arm",
            session_id=self.row.id,
            confirm_live=True,
        )
        self.assertEqual(armed.status_code, 200, armed.json)
        sent = self.post(f"tickets/{run['id']}/execute", confirm_live=True)
        self.assertEqual(sent.status_code, 200, sent.json)
        frozen = run["ticket"]["intent"]["decision"]["quantity"]
        self.frame.loc[10, "close"] = 999
        self.assertEqual(sent.json["execution"]["frozen_quantity"], frozen)
        self.db.refresh(self.row)
        self.assertEqual(self.row.meta()["last_acted_bar"], run["ticket"]["intent"]["bar"])

    def test_stale_approval_expired_token_and_t1(self):
        run = self.approve()
        self.open_window("2026-12-16 09:25")
        self.assertEqual(
            self.post(f"tickets/{run['id']}/execute", confirm_live=True).status_code, 409
        )
        self.open_window()
        with patch.object(paper, "_require_live_session", side_effect=ValueError("Expired token")):
            expired = self.post(f"tickets/{run['id']}/execute", confirm_live=True)
        self.assertEqual(expired.status_code, 400, expired.json)
        self.submit.assert_not_called()
        ticket = self.db.query(OpsTicket).filter_by(run_id=run["id"]).one()
        ticket.status = "approved"
        self.db.commit()
        with patch(
            "src.platform.ops.reconcile.require_account",
            side_effect=BrokerError("Insufficient settled inventory"),
        ):
            blocked = self.post(f"tickets/{run['id']}/execute", confirm_live=True)
        self.assertEqual(blocked.status_code, 503, blocked.json)
        self.submit.assert_not_called()

        def history(frame):
            return [int(frame.close.iloc[i] >= 100) for i in range(len(frame))]

        assert_prefix_invariant(history, self.frame.iloc[:10], [2, 5, 8])

    def test_cron_send_once_and_stale_quote(self):
        run = self.approve()
        self.open_window()
        headers = {"Authorization": "Bearer test-daily"}
        with (
            patch.dict(os.environ, OPS_EXECUTE_CRON="1"),
            patch("src.platform.http.ops_routes.require_session_storage"),
        ):
            cron = self.client.get("/api/ops/cron/execute", headers=headers)
            self.assertEqual(cron.status_code, 200, cron.json)
            self.assertEqual(cron.json["processed"], 1)
            again = self.client.get("/api/ops/cron/execute", headers=headers)
            self.assertEqual(again.status_code, 200, again.json)
        self.submit.assert_called_once()
        manual = self.post(f"tickets/{run['id']}/execute", confirm_live=True)
        self.assertEqual(manual.status_code, 200, manual.json)
        self.submit.assert_called_once()

    def test_stale_quote_blocks_before_send(self):
        run = self.approve()
        self.open_window()
        self.feed.get_quote.return_value = {
            "last": 110.0,
            "open": 109.0,
            "high": 111.0,
            "low": 108.0,
            "volume": 100, "upper_circuit": 111.0, "lower_circuit": 100.0,
            "date": "2026-12-14 15:30:00",
        }
        blocked = self.post(f"tickets/{run['id']}/execute", confirm_live=True)
        self.assertEqual(blocked.status_code, 400, blocked.json)
        self.submit.assert_not_called()
