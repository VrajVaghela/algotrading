import os
import tempfile
import unittest
from datetime import datetime
from uuid import uuid4

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/journal.db")

from src.api_server import app
from src.platform.auth import create_token, register_user
from src.platform.db import JournalEntry, get_session, init_db
from src.platform.journal import service
from src.platform import paper
from test_s5c_forecast_replay import spec, bars


class Diary(unittest.TestCase):
    def setUp(self):
        init_db()
        self.db = get_session()
        self.addCleanup(self.db.close)
        self.client = app.test_client()
        self.user, other = [register_user(self.db, f"{uuid4()}@example.com", "password") for _ in range(2)]
        self.uid = self.user.id
        self.headers = {"Authorization": "Bearer " + create_token(self.user)}
        self.other = {"Authorization": "Bearer " + create_token(other)}

    def test_notes_private_and_escaped(self):
        url = "/api/journal"
        self.assertEqual(self.client.get(url).status_code, 401)
        entry = self.client.post(url, headers=self.headers, json={"body": "<script>", "tags":["highlight"]}).json["entry"]
        period = datetime.now(service.IST).strftime("%Y-%m")
        export = self.client.get(url + "/report?period=" + period + "&format=html", headers=self.headers)
        self.assertIn("&lt;script&gt;", export.text)
        self.assertNotIn("<script>", export.text)
        self.assertIn("no-store", export.headers["Cache-Control"])
        path = f"{url}/{entry['id']}"
        self.assertEqual(self.client.put(path, headers=self.other, json={"body":"bad"}).status_code, 404)
        self.assertEqual(self.client.delete(path, headers=self.other).status_code, 404)
        self.assertEqual(self.client.put(path, headers=self.headers, json={"body":"edited"}).json["entry"]["body"], "edited")
        self.assertTrue(self.client.delete(path, headers=self.headers).json["success"])

    def test_source_retry_and_immutable(self):
        for _ in range(2):
            service.record(self.db.connection(), self.uid, "daily", 13, "Original", {})
        self.db.commit()
        entries = self.client.get("/api/journal", headers=self.headers).json["entries"]
        self.assertEqual(len(entries), 1)
        path = f"/api/journal/{entries[0]['id']}"
        self.assertEqual(self.client.delete(path, headers=self.headers).status_code, 403)
        self.assertEqual(self.client.put(path, headers=self.headers, json={"body":"bad"}).status_code, 403)

    def test_ist_boundary_and_prefix(self):
        first, end = service.period_bounds("2026-Q1")
        self.assertEqual(first, datetime(2025,12,31,18,30))
        self.assertEqual(end, datetime(2026,3,31,18,30))
        def add(when):
            self.db.add(JournalEntry(user_id=self.uid, kind="note", ref_kind="note", title="a",
                                     body="b", created_at=when))
            self.db.commit()
        add(first)
        report = service.report(self.db, self.uid, "2026-01")
        add(end)
        self.assertEqual(report, service.report(self.db, self.uid, "2026-01"))
        self.assertEqual(service.report(self.db, self.uid, "2026-Q1")["counts"], {"note":1})

    def test_trade_trace_and_emergency_stop(self):
        session = paper.start_paper_session(self.db, self.uid, bars(), spec(), market_meta={"dataset_timeframe":"1d"})
        paper.step_paper_session(self.db, session, bars(), bars=10)
        response = self.client.post(f"/api/paper/{session.id}/stop", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        entries = self.client.get("/api/journal", headers=self.headers).json["entries"]
        self.assertIn("follow-up", entries[0]["tags"])
        self.assertTrue({"risk","session","order","checkpoint"} <= {item["source"] for item in entries})
        self.assertEqual(self.client.get("/api/journal", headers=self.other).json["entries"], [])
