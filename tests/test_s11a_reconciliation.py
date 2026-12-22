"""Offline broker snapshots, cancellation races and as-of ledger replay."""

import json
import os
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from causality import assert_prefix_invariant
from test_s1_5_execution import bars, spec
from test_s5c_forecast_replay import bars as daily_bars
from test_s5c_forecast_replay import spec as forecast
from test_s6a_portfolio_weights import market
from test_s6b_portfolio_replay import PortfolioSpec, config, sample
from test_s10c_limits import LIMITS

from src.api_server import app
from src.platform import paper
from src.platform.auth import create_token, register_user
from src.platform.broker.angel import AngelBrokerAdapter
from src.platform.broker.base import (
    AccountSnapshot,
    BrokerError,
    BrokerTimeoutError,
    OrderResult,
)
from src.platform.broker.kite import KiteBrokerAdapter
from src.platform.db import OrderAudit, get_session, init_db
from src.platform.ops import reconcile
from src.platform.portfolio_risk.policies import settings


class Accounts(unittest.TestCase):
    def setUp(self):
        init_db()
        self.db = get_session()
        self.addCleanup(self.db.close)
        self.client = app.test_client()
        owner, other = [register_user(self.db, f"{uuid4()}@example.com", "password") for _ in range(2)]
        self.uid = owner.id
        self.headers = {"Authorization": "Bearer " + create_token(owner)}
        self.foreign = {"Authorization": "Bearer " + create_token(other)}
        settings(self.db, self.uid, "account", 0, {"version": 0, "limits": LIMITS})
        self.enterContext(
            patch.dict(
                os.environ,
                BROKER_LIVE_ENABLED="1",
                BROKER_LIVE_ALLOWED_USERS=str(self.uid),
                KITE_API_KEY="mock",
                KITE_ACCESS_TOKEN="fake",
                KITE_ACCOUNT_ID="fixture",
                KITE_OWNER_ID=str(self.uid),
            )
        )
        self.enterContext(patch.object(paper, "require_session_storage"))
        self.enterContext(patch.object(paper, "live_bar_is_fresh", return_value=True))
        self.adapter = Mock(name="mock-kite", supports_cancel=True)
        self.adapter.name = "kite"
        self.adapter.account_id.return_value = "fixture"
        self.snapshot = AccountSnapshot("fixture", 100000, {}, {}, {}, [])
        self.adapter.snapshot.return_value = self.snapshot
        self.enterContext(patch.object(paper, "get_broker", return_value=self.adapter))
        self.enterContext(patch.object(reconcile, "get_broker", return_value=self.adapter))
        self.submit = self.enterContext(patch.object(paper, "submit_and_reconcile"))
        self.lookup = self.enterContext(patch.object(paper, "reconcile_order"))
        self.submit.return_value = OrderResult(True, "kite", "123", "open")
        self.data = bars()

    def start(self, live=True):
        config = spec()
        config["sizing"]["value"] = 0.2
        meta = {"symbol": "RELIANCE", "dataset_timeframe": "5m"}
        if live:
            meta.update(
                execution_mode="live",
                confirm_live=True,
                broker="kite",
                timeframe="1d",
                resolved_source="live",
            )
        return paper.start_paper_session(self.db, self.uid, self.data.iloc[:2], config, market_meta=meta)

    def post(self, path, row, headers=None, **extra):
        return self.client.post(
            "/api/ops/" + path, headers=headers or self.headers, json={"session_id": row.id, **extra}
        )

    def test_cancel_is_owned_explicit_once_and_reconciles_late_fill(self):
        row = self.start()
        paper.step_paper_session(self.db, row, self.data.iloc[:3])
        path = "orders/123/cancel"
        self.assertEqual(self.post(path, row, self.foreign, confirm_cancel=True).status_code, 404)
        self.assertEqual(self.post(path, row, confirm_cancel="true").status_code, 400)
        self.adapter.supports_cancel = False
        self.assertEqual(self.post(path, row, confirm_cancel=True).status_code, 400)
        self.adapter.cancel_order.assert_not_called()
        self.adapter.supports_cancel = True
        self.adapter.get_order.return_value = OrderResult(
            True, "kite", "123", "open", raw={"tag": row.meta()["pending_order"]["tag"]}
        )
        self.lookup.return_value = OrderResult(
            True, "kite", "123", "cancelled", filled_quantity=3, average_price=101
        )
        self.snapshot.cash -= 303 * 1.001
        self.snapshot.positions["NSE:RELIANCE"] = 3
        response = self.post(path, row, confirm_cancel=True)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertTrue(response.json["matched"])
        self.assertEqual(self.post(path, row, confirm_cancel=True).status_code, 409)
        self.adapter.cancel_order.assert_called_once_with("123")
        self.db.refresh(row)
        self.assertEqual(json.loads(row.position_json)["shares"], 3)
        self.assertIsNone(row.meta()["pending_order"])
        events = self.db.query(OrderAudit).filter_by(session_id=row.id).all()
        self.assertEqual(sum(e.filled_delta for e in events), 3)
        self.assertIn("cancel_requested", [e.status for e in events])

    def test_account_not_one_session_and_no_btst(self):
        first, second = self.start(), self.start()
        self.submit.return_value = OrderResult(
            True, "kite", "124", "cancelled", filled_quantity=4, average_price=100
        )
        paper.step_paper_session(self.db, first, self.data.iloc[:3])
        self.snapshot.cash = 99600 - 0.4
        self.snapshot.unsettled["NSE:RELIANCE"] = 4
        self.assertTrue(self.post("reconcile", second).json["matched"])
        sell = {"symbol": "RELIANCE", "quantity": -4, "price": 100, "cost": 0.4}
        with self.assertRaisesRegex(BrokerError, "settled"):
            reconcile.require_account(self.db, first, first.meta(), sell)
        self.snapshot.settled = self.snapshot.unsettled
        self.snapshot.unsettled = {}
        reconcile.require_account(self.db, first, first.meta(), sell)
        self.snapshot.orders = [OrderResult(True, "kite", "unexpected", "open")]
        self.assertFalse(self.post("reconcile", second).json["matched"])
        self.snapshot.orders = []
        self.snapshot.cash -= 100
        self.assertFalse(self.post("reconcile", second).json["matched"])
        paper.step_paper_session(self.db, second, self.data.iloc[:3])
        self.submit.assert_called_once()
        self.assertIsNone(second.meta().get("pending_order"))

    def test_mismatch_or_expired_credentials_freeze_without_leaking(self):
        row = self.start()
        self.snapshot.account_id = "different"
        paper.step_paper_session(self.db, row, self.data.iloc[:3])
        self.submit.assert_not_called()
        self.adapter.snapshot.side_effect = BrokerError("confidential fixture")
        self.adapter.account_id.side_effect = BrokerError("confidential fixture")
        path = "/api/ops/health"
        self.assertEqual(self.client.get(path).status_code, 401)
        response = self.client.get(path, headers=self.headers)
        self.assertNotIn("confidential", response.text)
        self.assertFalse(response.json["brokers"]["kite"]["ok"])
        failure = self.post("reconcile", row)
        self.assertEqual(failure.status_code, 503)
        self.assertNotIn("confidential", failure.text)

    def test_switched_account_does_not_settle_another_accounts_order(self):
        row = self.start()
        paper.step_paper_session(self.db, row, self.data.iloc[:3])
        self.adapter.account_id.return_value = "another"
        self.assertEqual(self.post("reconcile", row).status_code, 503)
        self.lookup.assert_not_called()
        self.db.refresh(row)
        self.assertTrue(row.meta()["pending_order"])

    def test_timeout_restart_duplicate_partial_and_terminal(self):
        row = self.start()
        self.submit.side_effect = BrokerTimeoutError("no ACK")
        paper.step_paper_session(self.db, row, self.data.iloc[:3])
        self.db.expire_all()
        self.lookup.return_value = OrderResult(
            True, "kite", "124", "partial", filled_quantity=2, average_price=100
        )
        for _ in range(2):
            paper.step_paper_session(self.db, row, None)
        self.lookup.return_value = OrderResult(
            True, "kite", "124", "cancelled", filled_quantity=3, average_price=101
        )
        paper.step_paper_session(self.db, row, None)
        events = self.db.query(OrderAudit).filter_by(session_id=row.id).order_by(OrderAudit.id).all()
        self.assertEqual([e.filled_delta for e in events if e.filled_delta], [2, 1])
        self.assertAlmostEqual(sum(e.filled_delta * (e.fill_price or 0) for e in events), 303)
        self.assertEqual(len({e.intent_id for e in events}), 1)
        self.assertEqual([e.status for e in events].count("partial"), 1)
        self.submit.assert_called_once()
        result = self.client.get(f"/api/ops/divergence/{row.id}", headers=self.headers).json
        self.assertEqual(set(result["issues"]), {"slippage", "partial_fill"})
        self.assertAlmostEqual(result["residual_pnl"], 0)

    def test_portfolio_and_forecast_replay_from_checkpoints(self):
        panel = market(sample())
        portfolio = PortfolioSpec.parse(**config())
        book = paper.start_paper_session(
            self.db,
            self.uid,
            panel,
            portfolio.spec,
            initial_capital=portfolio.initial_capital,
            portfolio=portfolio,
        )
        daily = daily_bars()
        single = paper.start_paper_session(
            self.db, self.uid, daily, forecast(), market_meta={"dataset_timeframe": "1d"}
        )
        for row, data in ((single, daily), (book, panel)):
            paper.step_paper_session(self.db, row, data, bars=4)
            self.db.expire_all()
            paper.step_paper_session(self.db, row, data, bars=6)
            response = self.post("reconcile", row)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertTrue(response.json["matched"], response.json["issues"])
            self.assertEqual(len(response.json["history"]), 10)

    def test_paper_replay_and_slippage(self):
        row = self.start(False)
        paper.step_paper_session(self.db, row, self.data, bars=4)
        url = f"/api/ops/divergence/{row.id}"
        self.assertEqual(self.client.get(url, headers=self.foreign).status_code, 404)
        self.assertEqual(self.post("reconcile", row, self.foreign).status_code, 404)
        self.assertTrue(self.post("reconcile", row).json["matched"])
        result = self.client.get(url, headers=self.headers)
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(result.json["issues"], [])
        fills = json.loads(row.fills_json)
        fills[0]["price"] *= 1.01
        row.fills_json = json.dumps(fills)
        self.db.commit()
        changed = self.client.get(url, headers=self.headers).json
        self.assertIn("slippage", changed["issues"])
        self.assertAlmostEqual(changed["fills"][0]["slippage_bps"], 100.0)
        self.assertFalse(self.post("reconcile", row).json["matched"])
        self.db.refresh(row)
        with self.assertRaisesRegex(ValueError, "ledger mismatch"):
            paper.step_paper_session(self.db, row, self.data)

    def test_earlier_as_of_decisions_do_not_change(self):
        def run(data):
            row = self.start(False)
            paper.step_paper_session(self.db, row, data, bars=len(data), exhaust_completes=False)
            return self.client.get(f"/api/ops/divergence/{row.id}", headers=self.headers).json["history"]

        assert_prefix_invariant(run, self.data, [2, 3, 4])


class Adapters(unittest.TestCase):
    def test_kite_delivery_and_day_positions(self):
        broker = KiteBrokerAdapter("mock", "mock")
        symbol = {"exchange": "NSE", "tradingsymbol": "INFY"}
        data = {
            "user/profile": {"user_id": "ABC"},
            "user/margins/equity": {"available": {"cash": 10}},
            "portfolio/holdings": [{**symbol, "quantity": 4, "t1_quantity": 2}],
            "portfolio/positions": {"day": [{**symbol, "quantity": 1, "product": "CNC"}]},
            "orders": [],
        }
        with patch.object(broker, "_account_data", side_effect=data.__getitem__):
            snapshot = broker.snapshot()
        self.assertEqual(snapshot.settled, {"NSE:INFY": 4})
        self.assertEqual(snapshot.unsettled, {"NSE:INFY": 2})
        self.assertEqual(snapshot.positions, {"NSE:INFY": 1})

    def test_angel_unknown_settlement_is_not_available(self):
        with patch.dict(os.environ, ANGEL_API_KEY="mock", ANGEL_JWT_TOKEN="mock"):
            broker = AngelBrokerAdapter()
        rows = [{"quantity": 4, "tradingsymbol": "INFY-EQ", "exchange": "NSE"}]
        with patch.object(broker, "_account_data", return_value=rows), self.assertRaises(BrokerError):
            broker.holdings()
