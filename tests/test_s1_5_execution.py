"""Offline integration boundary: never use real feeds or order adapters."""

import json
from io import BytesIO
import os
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd
from sqlalchemy import create_engine, inspect, text

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/gate.db")
os.environ.setdefault("JWT_SECRET", "offline-integration-test-key-not-for-production")

from causality import assert_prefix_invariant
from src.api_server import app
from src.backtest_engine import run_backtest
from src.platform import db, paper
from src.platform.auth import create_token, register_user
from src.platform.broker.base import BrokerError, OrderResult
from src.platform.dsl import default_spec
from src.platform.dsl_strategy import DSLStrategy
from src.platform.marketdata.base import MarketDataError
from src.platform.risk import RiskConfig
from src.platform.sizing import CadenceError


def bars():
    dates = [*pd.date_range("2026-01-02 09:15", periods=2, freq="5min"),
             *pd.date_range("2026-01-05 09:15", periods=4, freq="5min")]
    close = pd.Series([99., 99., 100., 101., 89., 91.])
    return pd.DataFrame(dict(date=dates, open=close, high=close + 2,
                             low=close - 2, close=close, volume=100))


def spec(mode="percent_equity", **overrides):
    return default_spec(indicators=[], entry={"long": "close >= 100"}, exit={"long": "false"},
                        sizing={"mode": mode, "value": 20 if mode == "volatility_target" else 1,
                                "atr_period": 1}, **overrides)


class Storage(unittest.TestCase):
    def test_upgrade_twice_preserves_data(self):
        engine = create_engine("sqlite://")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE paper_sessions (id INTEGER PRIMARY KEY)"))
            conn.execute(text("INSERT INTO paper_sessions VALUES (3)"))
            conn.execute(text("CREATE TABLE strategies (id INTEGER PRIMARY KEY)"))
        with patch.object(db, "engine", engine):
            for _ in range(2):
                db._migrate_sqlite_columns()
        self.assertIn("step_lease", {c["name"] for c in inspect(engine).get_columns("paper_sessions")})
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT id, step_lease, portfolio_id FROM paper_sessions")).one(),
                             (3, None, None))

    def test_postgres_idempotent_ddl_does_not_hide_failures(self):
        with patch.object(db, "_IS_SQLITE", False), patch.object(db, "engine") as engine:
            execute = engine.begin.return_value.__enter__.return_value.execute
            db._migrate_step_lease()
            self.assertIn("ADD COLUMN IF NOT EXISTS portfolio_id", str(execute.call_args_list[0].args[0]))
            self.assertIn("ADD COLUMN IF NOT EXISTS step_lease", str(execute.call_args.args[0]))
            execute.side_effect = RuntimeError("migration denied")
            with self.assertRaises(RuntimeError):
                db._migrate_step_lease()


class Gate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.init_db()

    def setUp(self):
        self.session = db.get_session()
        self.addCleanup(self.session.close)
        self._new_owner()
        self.client = app.test_client()
        self.enterContext(patch.dict(os.environ, BROKER_LIVE_ENABLED="1",
                                    BROKER_LIVE_ALLOWED_USERS=str(self.uid),
                                    KITE_API_KEY="fake", KITE_ACCESS_TOKEN="fake"))
        self.submit = self.enterContext(patch.object(paper, "submit_and_reconcile"))
        self.enterContext(patch("src.platform.ops.reconcile.require_account"))
        self.lookup = self.enterContext(patch.object(paper, "reconcile_order"))
        self.enterContext(patch.object(paper, "get_broker"))
        self.enterContext(patch.object(paper, "live_bar_is_fresh", return_value=True))
        self.feed = self.enterContext(patch("src.platform.routes.load_market_frame"))
        self.market = dict(execution_mode="live", resolved_source="live", broker="kite",
                           symbol="RELIANCE", timeframe="1d", confirm_live=True)
        self.feed.return_value = bars(), dict(resolved_source="live", symbol="RELIANCE", timeframe="1d")

    def _new_owner(self):
        from uuid import uuid4
        user = register_user(self.session, f"gate-{uuid4()}@example.com", "password123")
        self.uid = user.id
        self.auth = {"Authorization": "Bearer " + create_token(user)}

    def start(self, strategy=None, *, independent=False, **meta):
        from src.platform.portfolio_risk.policies import settings
        # Each independent full-capital scenario needs a separate account.
        if independent:
            self._new_owner()
            os.environ["BROKER_LIVE_ALLOWED_USERS"] = str(self.uid)
        if not settings(self.session,self.uid,"account",0)["version"]:
            settings(self.session,self.uid,"account",0,{"version":0,"limits":{
                "position":1,"order_notional":1e6,"daily_orders":100,"drawdown":.95,"max_symbols":10,
            }})
        return paper.start_paper_session(self.session, self.uid, bars().iloc[:2],
                                         strategy or spec(), market_meta={**self.market, **meta})

    def test_sqlite_refused_live_or_serverless(self):
        for mode in ("live", "paper"):
            with patch.dict(os.environ, VERCEL="1" if mode == "paper" else ""):
                resp = self.client.post("/api/paper/start", headers=self.auth,
                                        json={**self.market, "execution_mode": mode, "spec": spec()})
                self.assertEqual(resp.status_code, 503, resp.text)
                self.assertIn("PostgreSQL", resp.text)
        self.submit.assert_not_called()

    def test_cadence_errors_reach_research_and_paper(self):
        strategy = spec("risk_percent")
        with patch("src.api_server.get_data", return_value=pd.concat([bars()] * 20, ignore_index=True)), \
                patch("src.api_server.get_dataset_timeframe", return_value=None):
            for tf in (None, "1w", "1wk", "1mo", "weekly", "monthly", "bad"):
                for route in ("optimize", "compare", "walk-forward"):
                    with self.subTest(route=route, tf=tf):
                        resp = self.client.post(f"/api/research/{route}", json={
                            "spec": strategy, "strategies": [{"spec": strategy}] * 2, "timeframe": tf})
                        self.assertEqual(resp.status_code, 400, resp.text)
                with self.assertRaises(CadenceError):
                    paper.start_paper_session(self.session, self.uid, bars(), strategy,
                                              market_meta={"explicit_timeframe": tf})
        preview = self.client.post("/api/research/sizing-preview", json={
            "mode": "risk_percent", "price": 100, "value": 1, "stop_loss_pct": 5, "timeframe": "1wk"})
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json["sizing"]["shares"], 200)
        self.feed.assert_not_called()

    def test_risk_override_before_live_start(self):
        for override in ({"risk": {"sizing_mode": "fixed_shares", "sizing_value": 2000}},
                         {"risk": {"sizing_mode": "risk_percent", "stop_loss_pct": 2}},
                         {"risk": {"atr_stop_mult": 4}}, {"risk": {"allow_short": True}},
                         {"broker_product": "MIS"}, {"broker": "angel"}):
            with self.subTest(override=override):
                response = self.client.post("/api/paper/start", headers=self.auth,
                                            json={**self.market, "spec": spec(), **override})
                self.assertEqual(response.status_code, 400, response.text)
        self.submit.assert_not_called()

    def test_upload_sidecar_and_intraday_warmup(self):
        from src import api_server
        from src.platform.marketdata.service import load_market_frame

        self.feed.side_effect = load_market_frame
        uploaded = bars().iloc[:2].copy()
        # dayfirst CSV parse would turn 2026-01-02 into a Sunday holiday.
        uploaded["date"] = pd.to_datetime(["2026-01-15 09:15", "2026-01-15 09:20"])
        csv = uploaded.to_csv(index=False).encode()
        upload = self.client.post("/api/upload", headers=self.auth, data={
            "file": (BytesIO(csv), "bars.csv"), "timeframe": "5m"})
        self.assertEqual(upload.status_code, 200, upload.text)
        key = f"user:{self.uid}"
        api_server._data_cache_by_key.pop(key)
        api_server._dataset_timeframe_by_key.pop(key)
        payload = {"data_source": "csv", "spec": spec("volatility_target")}
        resp = self.client.post("/api/research/sizing-preview", headers=self.auth, json=payload)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json["sizing"]["shares"], 0)
        self.assertEqual(api_server._dataset_timeframe_by_key[key], "5m")
        resp = self.client.post("/api/paper/start", headers=self.auth,
                                json={**payload, "timeframe": "1d"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("inconsistent", resp.text)

    def test_intraday_clock_and_fetch_mismatch(self):
        now = pd.Timestamp("2026-01-05 09:20", tz="Asia/Kolkata")
        self.assertTrue(paper.bar_is_complete("2026-01-05 09:15", "5m", now=now))
        self.assertFalse(paper.bar_is_complete("2026-01-05 09:20", "5m", now=now))
        with self.assertRaises(CadenceError):
            RiskConfig.from_spec(spec("risk_percent")).bind_frame_cadence(
                bars(), meta=self.market, request_timeframe="5m")

    @patch("src.platform.paper.require_session_storage")
    def test_mismatch_missing_price_and_retry_never_duplicate_fills(self, _storage):
        for raw, price in (({"quantity": 1000}, 100), ({"tradingsymbol": "WRONG"}, 100),
                           ({"tag": "other"}, 100), ({}, None)):
            with self.subTest(raw=raw, price=price):
                row = self.start(independent=True)
                self.submit.reset_mock()
                self.submit.return_value = OrderResult(True, "kite", "a", "filled",
                                                       filled_quantity=2, average_price=price, raw=raw)
                view = paper.step_paper_session(self.session, row, bars().iloc[:3])
                self.assertEqual(view["cash"], 100000)
                self.assertIsNone(view["position"])
                self.assertTrue(view["pending_order"])
                self.lookup.return_value = OrderResult(True, "kite", "a", "filled",
                                                       filled_quantity=2, average_price=100)
                for _ in range(2):
                    view = paper.step_paper_session(self.session, row, bars().iloc[:3])
                self.assertAlmostEqual(view["cash"], 100000 - 200 * 1.001)
                self.assertEqual([f["quantity"] for f in view["fills"] if "quantity" in f], [2])
                self.submit.assert_called_once()

    @patch("src.platform.paper.require_session_storage")
    def test_live_restored_and_direct_policy(self, _storage):
        row = self.start()
        sid = row.id
        for strategy in (spec("fixed_shares"), spec("volatility_target"),
                         spec("risk_percent", constraints={"stop_loss_pct": 4}),
                         spec(constraints={"atr_stop_mult": 2}), spec(version=2),
                         spec(forecast={}), spec(execution={"product": "MIS"}),
                         spec(constraints={"allow_short": True})):
            with self.subTest(strategy=strategy):
                with self.assertRaises(ValueError):
                    self.start(strategy)
                row.spec_json = json.dumps(strategy)
                self.session.commit()
                with self.assertRaises(ValueError):
                    paper.step_paper_session(self.session, row, bars())
                response = self.client.post(f"/api/paper/{sid}/step", headers=self.auth, json={})
                self.assertEqual(response.status_code, 400, response.text)
                self.session.refresh(row)
                self.assertIsNone(row.step_lease)
        self.submit.assert_not_called()
        with self.assertRaises(BrokerError):
            self.start(confirm_live=False)

    @patch("src.platform.paper.require_session_storage")
    def test_owner_only_release_and_recheck_after_intent(self, _storage):
        row = self.start()
        row = paper.claim_session_for_step(self.session, row.id, self.uid)
        lease = row.step_lease
        paper.release_session_step(self.session, row)
        self.session.refresh(row)
        self.assertEqual(row.step_lease, lease)
        original = paper.commit_owned_session

        def recover(db_session, current, token, values):
            original(db_session, current, token, values)
            current.step_lease = "new-owner"
            db_session.commit()

        with patch.object(paper, "commit_owned_session", side_effect=recover):
            with self.assertRaises(paper.StepLeaseLost):
                paper.step_paper_session(self.session, row, bars().iloc[:3], lease=lease)
        self.submit.assert_not_called()

    @patch("src.platform.paper.require_session_storage")
    def test_pending_cancel_reconciles_under_disabled_gate(self, _storage):
        row = self.start()
        self.submit.return_value = OrderResult(True, "kite", "a", "partial", filled_quantity=2, average_price=100)
        self.lookup.return_value = OrderResult(True, "kite", "a", "cancelled", filled_quantity=3, average_price=101)
        paper.step_paper_session(self.session, row, bars().iloc[:3])
        row.spec_json = json.dumps(spec("fixed_shares"))
        self.session.commit()
        with patch.dict(os.environ, BROKER_LIVE_ENABLED="0"), patch("src.platform.routes.require_session_storage"):
            resp = self.client.post(f"/api/paper/{row.id}/step", headers=self.auth, json={})
        self.assertEqual(resp.status_code, 200, resp.text)
        result = resp.json["session"]
        self.assertIsNone(result["pending_order"])
        self.assertEqual(result["position"]["shares"], 3)
        self.assertAlmostEqual(result["cash"], 100000 - 303 * 1.001)
        self.submit.assert_called_once()

    @patch("src.platform.paper.require_session_storage")
    def test_acknowledged_buy_settles_without_feed_on_step_or_stop(self, _storage):
        self.enterContext(patch("src.platform.routes.require_session_storage"))
        self.feed.side_effect = MarketDataError("candles unavailable")
        for action, status in (("step", "active"), ("stop", "stopped")):
            with self.subTest(action=action):
                row = self.start(independent=True)
                self.submit.reset_mock()
                self.lookup.reset_mock()
                self.submit.return_value = OrderResult(True, "kite", "a", "open")
                ack = paper.step_paper_session(self.session, row, bars().iloc[:3])
                self.assertIsNone(ack["position"])
                self.lookup.return_value = OrderResult(True, "kite", "a", "filled",
                                                       filled_quantity=2, average_price=101)
                with patch.dict(os.environ, BROKER_LIVE_ENABLED="0"), \
                        patch.object(paper, "_live_predicates", side_effect=AssertionError("no signals")):
                    resp = self.client.post(f"/api/paper/{row.id}/{action}", headers=self.auth, json={})
                self.assertEqual(resp.status_code, 200, resp.text)
                result = resp.json["session"]
                self.assertEqual(result["status"], status)
                self.assertIsNone(result["pending_order"])
                self.assertEqual(result["position"]["shares"], 2)
                self.assertAlmostEqual(result["cash"], 100000 - 202 * 1.001)
                self.assertAlmostEqual(result["equity"], 100000 - .202)
                self.assertEqual(result["market_data"]["last_acted_bar"], ack["market_data"]["last_acted_bar"])
                self.session.refresh(row)
                self.assertIsNone(row.step_lease)
                self.assertEqual(row.cash, result["cash"])
                self.lookup.assert_called_once()
                self.submit.assert_called_once()
        self.feed.assert_not_called()

    @patch("src.platform.paper.require_session_storage")
    def test_stopped_order_retries_are_owner_only_and_never_resume(self, _storage):
        self.enterContext(patch("src.platform.routes.require_session_storage"))
        row = self.start()
        self.submit.return_value = OrderResult(True, "kite", "a", "open")
        paper.step_paper_session(self.session, row, bars().iloc[:3])
        url = f"/api/paper/{row.id}"
        with db.get_session() as other:
            foreign = register_user(other, "not-the-owner@example.com", "password123")
            headers = {"Authorization": "Bearer " + create_token(foreign)}
        self.assertEqual(self.client.post(url + "/stop", headers=headers, json={}).status_code, 404)
        self.lookup.side_effect = [BrokerError("unavailable"),
                                   OrderResult(True, "kite", "a", "partial", filled_quantity=2, average_price=90),
                                   OrderResult(True, "kite", "a", "filled", filled_quantity=3, average_price=100)]
        stopped = self.client.post(url + "/stop", headers=self.auth, json={})
        self.assertEqual(stopped.status_code, 200, stopped.text)
        self.assertEqual(stopped.json["session"]["status"], "stopped")
        self.assertTrue(stopped.json["session"]["pending_order"])
        self.assertTrue(stopped.json["session"]["waiting_for_fill"])
        self.assertEqual(self.client.post(url + "/step", headers=headers, json={}).status_code, 404)
        for action, qty in (("step", 2), ("step", 3), ("stop", 3)):
            resp = self.client.post(url + "/" + action, headers=self.auth, json={})
            self.assertEqual(resp.status_code, 200, resp.text)
            result = resp.json["session"]
            self.assertEqual(result["status"], "stopped")
            self.assertEqual(result["position"]["shares"], qty)
        self.assertIsNone(result["pending_order"])
        self.assertEqual([f["quantity"] for f in result["fills"] if "quantity" in f], [2, 1])
        self.assertAlmostEqual(result["cash"], 100000 - 300 * 1.001)
        self.assertEqual(self.client.post(url + "/step", headers=self.auth, json={}).status_code, 400)
        self.assertEqual(self.lookup.call_count, 3)
        self.submit.assert_called_once()
        self.feed.assert_not_called()

    @patch("src.platform.paper.require_session_storage")
    def test_stop_fences_inflight_worker_and_stopped_lookup(self, _storage):
        self.enterContext(patch("src.platform.routes.require_session_storage"))
        row = self.start()
        self.submit.return_value = OrderResult(True, "kite", "a", "open")
        paper.step_paper_session(self.session, row, bars().iloc[:3])
        claimed = paper.claim_session_for_step(self.session, row.id, self.uid)
        old_lease = claimed.step_lease
        url = f"/api/paper/{row.id}"

        def during_lookup(**kwargs):
            with db.get_session() as reader:
                self.assertEqual(reader.get(db.PaperSession, row.id).status, "stopped")
            with app.test_client() as client:
                resp = client.post(url + "/step", headers=self.auth, json={})
                self.assertEqual(resp.status_code, 409, resp.text)
            return OrderResult(True, "kite", "a", "open")

        self.lookup.side_effect = during_lookup
        resp = self.client.post(url + "/stop", headers=self.auth, json={})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.lookup.assert_called_once()
        with self.assertRaises(paper.StepLeaseLost):
            paper.commit_owned_session(self.session, claimed, old_lease, {"status": "active"})
        self.session.refresh(row)
        self.assertEqual(row.status, "stopped")
        self.assertIsNone(row.step_lease)
        self.assertIsNotNone(row.meta()["pending_order"])
        self.submit.assert_called_once()

    @patch("src.platform.paper.require_session_storage")
    def test_live_watermark_intents_and_book_are_causal(self, _storage):
        self.submit.return_value = OrderResult(True, "kite", "a", "filled", filled_quantity=2, average_price=100)

        def run(frame):
            row = self.start(independent=True)
            history = []
            for i in range(1, len(frame) + 1):
                self.submit.reset_mock()
                view = paper.step_paper_session(self.session, row, frame.iloc[:i])
                intent = self.submit.call_args.kwargs if self.submit.called else {}
                history.append((view["market_data"]["last_acted_bar"], intent.get("side"),
                                intent.get("quantity"), view["position"], view["cash"], view["equity"]))
            return history

        self.assertEqual(run(bars())[2][1:3], ("BUY", 999))
        assert_prefix_invariant(run, bars(), [2, 3, 4])

    def test_simulated_ledger_and_stops_survive_restart_and_future_shocks(self):
        def run(frame):
            meta = dict(resolved_source="csv", dataset_timeframe="5m")
            risk = RiskConfig.from_spec(strategy).bind_frame_cadence(frame, meta=meta)
            bt = run_backtest(frame, DSLStrategy(spec=strategy), risk=risk)
            row = paper.start_paper_session(self.session, self.uid, frame, strategy, market_meta=meta)
            history = []
            for i in range(len(frame)):
                self.session.expire_all()
                result = paper.step_paper_session(self.session, row, frame, exhaust_completes=False)
                for key in ("cash", "equity"):
                    self.assertAlmostEqual(result[key], bt.equity_curve[key].iloc[i], places=6)
                history.append((result["position"], result["cash"], result["equity"],
                                result["fills"], result["market_data"]["halted"]))
            return history

        for mode in ("volatility_target", "risk_percent"):
            strategy = spec(mode)
            self.assertIsNotNone(run(bars())[2][0])
            assert_prefix_invariant(run, bars(), [1, 2, 3, 4, 5])

    def test_negative_control(self):
        with self.assertRaises(AssertionError):
            assert_prefix_invariant(lambda frame: frame.close.shift(-1), bars(), [2, 3])
