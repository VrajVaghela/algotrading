"""Saved portfolios are private snapshots, never editable account state."""

import unittest
from unittest.mock import patch

from causality import assert_prefix_invariant
from test_s6b_portfolio_replay import config, market, sample

from src.api_server import app
from src.platform.auth import create_token, register_user
from src.platform.db import get_session, init_db


class SavedPortfolios(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = app.test_client()
        with get_session() as db:
            cls.owner, cls.other = [
                {"Authorization": "Bearer " + create_token(register_user(db, email, "secret12"))}
                for email in ("saved-owner@example.com", "saved-other@example.com")
            ]

    def test_conversion_replay_edit_and_delete(self):
        client = self.client
        watch = client.post(
            "/api/watchlists", headers=self.owner, json={"name": "Industries", "symbols": list("ABCDE")}
        ).json["watchlist"]
        conversion = f"/api/watchlists/{watch['id']}/to-portfolio"
        self.assertEqual(client.post(conversion, json={}, headers=self.other).status_code, 404)
        create = client.post(conversion, json=config(idm="auto"), headers=self.owner)
        self.assertEqual(create.status_code, 200, create.text)
        record = create.json["portfolio"]
        root = f"/api/portfolios/{record['id']}"
        self.assertEqual(record["name"], "Industries")
        self.assertEqual(client.get("/api/portfolios", headers=self.other).json["portfolios"], [])
        for method, suffix in (
            ("GET", ""),
            ("PUT", ""),
            ("DELETE", ""),
            ("POST", "/checks"),
            ("POST", "/backtest"),
        ):
            self.assertEqual(
                client.open(root + suffix, method=method, headers=self.other, json={}).status_code, 404
            )
        with patch("src.platform.http.forecast_routes.panel_for_request", return_value=market(sample(38))):
            result = client.post(root + "/backtest", json={}, headers=self.owner)
        self.assertEqual(result.status_code, 200, result.text)
        report = result.json
        run = report["run_id"]
        self.assertIn("daily", report["tearsheet"])
        self.assertGreater(report["tearsheet"]["symbols"]["A"]["turnover"], 0)
        self.assertEqual(
            report["tearsheet"]["symbols"]["A"]["turnover"], report["portfolio"]["checks"]["A"]["round_trips"]
        )
        self.assertEqual(client.get(root, headers=self.owner).json["runs"][0]["id"], run)
        edit = client.put(
            root, headers=self.owner, json={**config(), "name": "New", "initial_capital": 45000}
        )
        self.assertEqual(edit.status_code, 200, edit.text)
        stored = f"/api/portfolios/runs/{run}"
        self.assertEqual(client.get(stored, headers=self.other).status_code, 404)
        with patch("src.platform.http.forecast_routes.panel_for_request", side_effect=AssertionError):
            replay = client.post(root + "/checks", headers=self.owner, json={"run_id": run})
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(replay.json["portfolio"], report["portfolio"])
            self.assertEqual(replay.json["tearsheet"], report["tearsheet"])
            saved = client.get(stored, headers=self.owner).json
            self.assertEqual(saved["inputs"]["config"]["initial_capital"], 25000)
            self.assertEqual(saved["portfolio"], report["portfolio"])
        self.assertEqual(client.delete(root, headers=self.owner).status_code, 200)
        self.assertEqual(client.get(root, headers=self.owner).status_code, 404)
        self.assertEqual(client.get(stored, headers=self.owner).status_code, 200)

    def test_validation_and_active_reference(self):
        client = self.client
        path = "/api/portfolios"
        self.assertEqual(client.post(path, json=config()).status_code, 401)
        for bad in (
            {"name": ""},
            {"portfolio": {"method": "broken"}},
            {"execution_mode": "live"},
            {"initial_capital": -1},
            {"timeframe": "1h"},
            {"engine_state": {}},
        ):
            self.assertEqual(
                client.post(path, headers=self.owner, json={**config(), "name": "Draft", **bad}).status_code,
                400,
            )
        record = client.post(path, headers=self.owner, json={**config(), "name": "Active"}).json["portfolio"]
        pid = record["id"]
        with patch("src.platform.http.forecast_routes.panel_for_request", return_value=market(sample())):
            for headers, status in ((self.other, 404), (self.owner, 200)):
                start = client.post("/api/paper/start", headers=headers, json={"portfolio_id": pid})
                self.assertEqual(start.status_code, status, start.text)
        self.assertEqual(client.delete(f"{path}/{pid}", headers=self.owner).status_code, 409)
        sid = start.json["session"]["id"]
        self.assertEqual(client.post(f"/api/paper/{sid}/stop", headers=self.owner, json={}).status_code, 200)
        self.assertEqual(client.delete(f"{path}/{pid}", headers=self.owner).status_code, 200)

    def test_prefix_after_snapshot_roundtrip(self):
        import json

        from src.platform.portfolio.runner import PortfolioSpec, run_portfolio
        from src.platform.portfolio.snapshots import freeze, restore

        def history(data):
            cfg = PortfolioSpec.parse(**config())
            panel, cfg = restore(json.loads(json.dumps(freeze(market(data), cfg))))
            return run_portfolio(panel, cfg).history

        assert_prefix_invariant(history, sample(10), [2, 5])
