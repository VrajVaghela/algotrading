"""Offline owner and account boundaries for readiness, including mocked execution."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/readiness.db")

from src.api_server import app
from src.platform import paper
from src.platform.auth import create_token, register_user
from src.platform.db import JournalEntry, ResearchRun, ResearchHoldout, init_db, get_session
from src.platform.journal import checklists as checks
from src.platform.journal.service import IST
from src.platform.ops import audit
from src.platform.portfolio_risk.policies import settings
from test_s1_5_execution import spec
from test_s5c_forecast_replay import bars
from test_s10c_limits import LIMITS
import test_s11c_tickets

FIT = dict(hours_per_day=1, capital=50, daily_icv=100, expected_sr=.4,
           skills="beginner", goal="growth", drawdown_tolerance=.1)
PATH = "/api/journal/go-live-checklist"


class Readiness(unittest.TestCase):
    def setUp(self):
        init_db()
        self.db = get_session()
        self.addCleanup(self.db.close)
        self.client = app.test_client()
        self.user, other = [register_user(self.db, f"{uuid4()}@example.com", "password") for _ in range(2)]
        self.uid = self.user.id
        self.headers = {"Authorization": "Bearer " + create_token(self.user)}
        self.other = {"Authorization": "Bearer " + create_token(other)}
        self.enterContext(patch.dict(os.environ, KITE_OWNER_ID=str(self.uid),
                                     KITE_ACCOUNT_ID="mock", BROKER_LIVE_ENABLED=""))
        self.enterContext(patch.object(checks.reconcile, "health", return_value={"brokers":{"kite":{"ok":True}}}))
        self.config = spec(universe={"symbols":["ABC"], "timeframe":"1d"}, execution={"fill":"next_open"})
        self.meta = dict(timeframe="1d", symbol="ABC", resolved_source="live", basis="unadjusted",
                         evidence_broker="kite", evidence_account=audit.account_key("kite"))
        self.row = paper.start_paper_session(self.db, self.uid, bars(), self.config, market_meta=self.meta)
        self.url = PATH + "?session_id=" + str(self.row.id)

    def test_fit_and_invalid_input(self):
        response = self.client.post("/api/journal/fit-questionnaire", json=FIT, headers=self.headers)
        self.assertEqual(response.json["cadence"], "end_of_day")
        self.assertGreater(response.json["minimum_capital"], FIT["capital"])
        self.assertTrue(response.json["warnings"])
        self.assertEqual(response.json["band"]["target"], .1)
        with self.assertRaises(ValueError):
            checks.fit(dict(FIT, hours_per_day=False))

    def test_review_requires_reason_and_exact_owner_spec_account(self):
        self.assertEqual(self.client.get(self.url, headers=self.other).status_code, 404)
        answers = {"session_id": self.row.id, "discipline":True, "acknowledge_significance":True}
        self.assertEqual(self.client.post(PATH, headers=self.headers, json=answers).status_code, 400)
        response = self.client.post(PATH, headers=self.headers, json=dict(answers, reason="Small sample"))
        self.assertTrue(response.json["checks"]["significance_review"])
        self.assertFalse(response.json["ready"])
        with patch.dict(os.environ, KITE_ACCOUNT_ID="another"):
            self.assertFalse(self.client.get(self.url, headers=self.headers).json["checks"]["discipline"])
        self.row.spec_json = json.dumps(dict(self.config, name="revised"))
        self.db.commit()
        self.assertFalse(self.client.get(self.url, headers=self.headers).json["checks"]["discipline"])

    def test_real_time_evidence_cannot_be_backfilled(self):
        key = checks.binding(self.row)
        now = datetime.now(IST).replace(hour=16, minute=30, second=0, microsecond=0)
        for days in [0, 7, 14, 21, 28, -1]:
            when = now - timedelta(days=days)
            for source in ["csv", "live"]:
                point = dict(key, mode="paper", source=source, date=when.date().isoformat())
                self.db.add(JournalEntry(user_id=self.uid, ref_id=self.row.id, ref_kind="checkpoint",
                                         title="test", body="", kind="auto", detail_json=json.dumps(point),
                                         created_at=when.astimezone(timezone.utc).replace(tzinfo=None)))
        self.db.commit()
        dates = checks.forward_days(self.db, self.row, key, now.astimezone(timezone.utc).replace(tzinfo=None))
        self.assertEqual(len(dates), 5)
        self.assertEqual(checks.forward_days(self.db, self.row, dict(key, account="wrong"),
                                             now.replace(tzinfo=None)), [])

    def test_strict_live_start_and_warning_only(self):
        settings(self.db, self.uid, "account", 0, {"version":0,"limits":LIMITS})
        args = {"spec":self.config,"execution_mode":"live","confirm_live":True,"broker":"kite"}
        with (patch.dict(os.environ, BROKER_LIVE_ENABLED="1", BROKER_LIVE_ALLOWED_USERS=str(self.uid),
                         REQUIRE_GO_LIVE_CHECKLIST="1", BROKER_PROVIDER="kite"),
              patch("src.platform.routes.credentials_present", return_value=True),
              patch("src.platform.routes.require_session_storage"), patch.object(paper,"_require_live_session"),
              patch("src.platform.routes._load_frame_for_request", return_value=(bars(),self.meta)),
              patch.object(paper,"submit_and_reconcile") as send):
            result = self.client.post("/api/paper/start", json=args, headers=self.headers)
            self.assertEqual(result.status_code,400,result.json)
            self.assertIn("four_weeks_forward_paper", result.json.get("readiness", {}).get("gaps", []), result.json.get("error"))
            os.environ["REQUIRE_GO_LIVE_CHECKLIST"]="0"
            result = self.client.post("/api/paper/start", json=args, headers=self.headers)
            self.assertEqual(result.status_code,200,result.json)
            self.assertIn("current_costs",result.json["warnings"])
            send.assert_not_called()

    def test_complete_matching_review_then_changed_commission(self):
        from test_s4b_robustness import bars as history
        frame = history(120)
        self.config["sizing"]["value"] = 10
        self.row = paper.start_paper_session(self.db, self.uid, frame, self.config, market_meta=self.meta)
        self.url = PATH + "?session_id=" + str(self.row.id)
        settings(self.db, self.uid, "account", 0, {"version":0, "limits":LIMITS})
        paper.step_paper_session(self.db, self.row, frame, bars=120, exhaust_completes=False)
        key = checks.binding(self.row)
        now = datetime.now(IST)
        for days in (1, 8, 15, 22, 29):
            then = (now - timedelta(days=days)).replace(hour=16)
            detail = dict(key, mode="paper", source="live", date=then.date().isoformat(), equity=100000)
            self.db.add(JournalEntry(user_id=self.uid, ref_id=self.row.id, ref_kind="checkpoint",
                                     title="simulated forward close", body="", kind="auto",
                                     detail_json=json.dumps(detail),
                                     created_at=then.astimezone(timezone.utc).replace(tzinfo=None)))
        self.add_holdout(key["spec_hash"])
        card = dict(verified=True, source="fixture", version="test", max_side_rate=.0001,
                    effective=now.date().isoformat(), expires=(now.date()+timedelta(days=1)).isoformat())
        with patch.dict(os.environ, CNC_FEE_LIMITS_JSON=json.dumps({"kite":card})):
            review = dict(session_id=self.row.id, reason="Small sample", acknowledge_significance=True,
                          **dict.fromkeys(checks.ACKS, True))
            result = self.client.post(PATH, headers=self.headers, json=review)
            self.assertEqual(result.status_code, 200, result.json.get("error"))
            self.db.refresh(self.row)
            self.assertTrue(result.json["ready"], (result.json["gaps"], result.json["feasibility"],
                            self.row.bar_index, len(json.loads(self.row.fills_json)), json.loads(self.row.equity_json)[-1]))
            self.row.commission *= 2
            self.db.commit()
            changed = self.client.get(self.url, headers=self.headers).json
            self.assertFalse(changed["ready"])
            self.assertFalse(changed["checks"]["discipline"])

    def test_holdout_rerun_invalidates_evidence(self):
        lock = self.add_holdout(checks.binding(self.row)["spec_hash"])
        self.assertTrue(self.client.get(self.url, headers=self.headers).json["checks"]["one_clean_holdout"])
        lock.state="contaminated"
        self.db.commit()
        self.assertFalse(self.client.get(self.url, headers=self.headers).json["checks"]["one_clean_holdout"])

    def add_holdout(self, key):
        lock = ResearchHoldout(user_id=self.uid, chosen_spec_hash=key, family_hash="test", dataset_id="test",
                               cutoff=5, snapshot_json="{}", state="used", used_at=datetime.now(timezone.utc).replace(tzinfo=None))
        self.db.add(lock)
        self.db.flush()
        self.db.add(ResearchRun(user_id=self.uid, kind="holdout", spec_hash=key,
                                params_json=json.dumps({"holdout_id":lock.id}), result_json='{"state":"used"}'))
        self.db.commit()
        return lock


class MockDispatch(unittest.TestCase):
    def setUp(self):
        self.t = test_s11c_tickets.Tickets()
        self.addCleanup(self.t.doCleanups)
        self.t.setUp()

    def test_order_diary_and_arming(self):
        t = self.t
        run = t.approve()
        t.open_window()
        with patch.dict(os.environ, REQUIRE_GO_LIVE_CHECKLIST="1"):
            result = t.post("arm",session_id=t.row.id,confirm_live=True)
            self.assertEqual(result.status_code,400)
            t.submit.assert_not_called()
        result = t.post(f"tickets/{run['id']}/execute",confirm_live=True)
        self.assertEqual(result.status_code,200,result.json)
        rows = t.client.get("/api/journal",headers=t.headers).json["entries"]
        self.assertTrue({"session","daily","ticket","order"} <= {r["source"] for r in rows})
        self.assertTrue(any(r["source"]=="order" and r["detail"]["filled_delta"] for r in rows))
        t.submit.assert_called_once()

    def test_rejection_is_audited_without_a_fill(self):
        from src.platform.broker.base import OrderResult
        t = self.t
        run = t.approve()
        t.open_window()
        t.submit.return_value = OrderResult(False, "kite", "mock", "rejected", filled_quantity=0)
        result = t.post(f"tickets/{run['id']}/execute", confirm_live=True)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json["run"]["ticket"]["status"], "blocked")
        entries = t.client.get("/api/journal", headers=t.headers).json["entries"]
        self.assertTrue(any(r["source"] == "order" and r["detail"]["status"] == "rejected"
                            and r["detail"]["filled_delta"] == 0 for r in entries))

    def test_profile_is_not_proof_of_open_market(self):
        t = self.t
        run = t.approve()
        t.open_window()
        t.adapter.market_status.return_value = {"ok":True}
        result = t.post(f"tickets/{run['id']}/execute",confirm_live=True)
        self.assertEqual(result.status_code,400)
        t.submit.assert_not_called()

    def test_fit_to_mock_fill_uses_same_strategy_and_diary(self):
        from test_s4b_robustness import bars as history
        from src.platform.broker.base import OrderResult
        from src.platform.library import get_builtin

        t = self.t
        uid = t.owner.id
        self.enterContext(patch.dict(os.environ, KITE_OWNER_ID=str(uid), REQUIRE_GO_LIVE_CHECKLIST="0"))
        self.enterContext(patch.object(checks.reconcile, "health",
                                       return_value={"brokers":{"kite":{"ok":True}}}))

        def post(path, **data):
            result = t.client.post("/api/" + path, json=data, headers=t.headers)
            self.assertEqual(result.status_code, 200, result.json.get("error"))
            return result.json

        profile = post("journal/fit-questionnaire", **FIT)
        template = get_builtin(profile["template"])["spec"]
        template["universe"]["symbols"] = ["ABC"]
        template["execution"] = {"fill": "next_open"}
        for indicator, length in zip(template["indicators"], [2, 4]):
            indicator["params"]["period"] = length
        with patch("src.platform.routes._load_frame_for_request", return_value=(history(380), t.meta.copy())):
            selection = post("research/walk-forward-v2", spec=template, train_bars=252, folds=2)
            post("research/significance", spec=template, draws=5, nulls=["bootstrap"])
            frozen = post("research/holdout-test", holdout_id=selection["holdout"]["id"])["spec"]
        with patch("src.platform.routes._load_frame_for_request", return_value=(t.frame.iloc[:10], t.meta.copy())):
            simulation = post("paper/start", spec=frozen, broker="kite")["session"]
        t.load.return_value = t.frame.iloc[:10], {k: t.meta[k] for k in ("symbol", "timeframe", "resolved_source", "basis")}
        post(f"paper/{simulation['id']}/step", bars=10)
        post("ops/daily-run", session_id=simulation["id"], mode="semi")
        report = post("journal/go-live-checklist", session_id=simulation["id"], discipline=True)
        self.assertTrue(report["checks"]["one_clean_holdout"])
        self.assertTrue(report["checks"]["significance_review"])
        self.assertFalse(report["checks"]["four_weeks_forward_paper"])
        t.row = paper.start_paper_session(t.db, uid, t.frame.iloc[:9], frozen, market_meta=t.meta)
        self.assertEqual(checks.binding(t.row)["spec_hash"], report["spec_hash"])
        run = t.approve()
        t.open_window()
        t.submit.return_value = OrderResult(True, "kite", "mock", "filled", filled_quantity=1, average_price=110)
        post(f"ops/tickets/{run['id']}/execute", confirm_live=True)
        t.submit.assert_called_once()
        entries = t.client.get("/api/journal", headers=t.headers).json["entries"]
        expected = {"fit", "walk_forward", "significance", "holdout", "session", "checkpoint",
                    "daily", "review", "ticket", "order"}
        self.assertFalse(expected - {r["source"] for r in entries})
