"""Atomic projections, scoped policy versions, lease-safe reservations and causal halts."""

import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from causality import assert_prefix_invariant
from test_s1_5_execution import bars, spec
from test_s5c_forecast_replay import bars as daily_bars
from test_s5c_forecast_replay import batch
from test_s5c_forecast_replay import spec as forecast
from test_s6a_portfolio_weights import market, returns
from test_s8a_mean_reversion import basket

from src.api_server import app
from src.platform import paper
from src.platform.auth import create_token, register_user
from src.platform.broker.base import OrderResult
from src.platform.db import Portfolio, get_session, init_db
from src.platform.portfolio.runner import PortfolioSpec, run_portfolio
from src.platform.portfolio_risk.limits import PRESET, Gate, pre_trade_check
from src.platform.portfolio_risk.policies import settings

LIMITS = {
    **PRESET,
    "position": 1.0,
    "order_notional": 1e5,
    "daily_orders": 10,
    "drawdown": 0.1,
    "max_symbols": 2,
}


def order(qty, symbol="ABC", cost=0.0):
    return {"symbol": symbol, "quantity": qty, "price": 10.0, "cost": cost}


class Checks(unittest.TestCase):
    def test_pending_costs_cash_and_verified_reductions(self):
        state = {"cash": 100.0, "equity": 100.0, "positions": {}, "marks": {}}
        result = pre_trade_check([order(5), order(5, "B", 0.01)], state, LIMITS)
        self.assertEqual(result["reasons"], ["cash", "gross"])
        self.assertFalse(pre_trade_check([order(4)], {**state, "pending": [order(7)]}, LIMITS)["allowed"])
        unconfirmed = {**state, "pending": [order(7)], "halted": True}
        self.assertFalse(pre_trade_check([order(-5)], unconfirmed, LIMITS)["allowed"])
        self.assertFalse(
            pre_trade_check([order(11, "B")], {**state, "pending": [order(-4)]}, LIMITS)["allowed"]
        )
        state.update(positions={"ABC": 5}, marks={"ABC": 10}, cash=50.0, halted=True)
        self.assertFalse(pre_trade_check([order(-5)], {**state, "pending": [order(-1)]}, LIMITS)["allowed"])
        self.assertTrue(pre_trade_check([order(-5)], state, LIMITS)["allowed"])
        for changes in ([order(-6)], [order(2)], [order(-5), order(1, "B")]):
            self.assertIn("drawdown", pre_trade_check(changes, state, LIMITS)["reasons"])

    def test_day_changes_in_ist_and_drawdown_stays_latched(self):
        gate = Gate({**LIMITS, "daily_orders": 1}, 100.0)
        date = "2025-05-03T18:29:00Z"
        self.assertTrue(gate.check("execution", date, [order(1)], {}, {}, 100.0))
        self.assertFalse(gate.check("intent", date, [order(1)], {}, {}, 100.0))
        gate.mark(date, 96.0)
        self.assertTrue(gate.state["daily_halt"])
        gate.mark("2025-05-03T18:30:00Z", 96.0)
        self.assertFalse(gate.state["daily_halt"])
        self.assertEqual(gate.state["orders"], 0)
        gate.mark("2025-05-04", 89.0)
        gate.mark("2025-05-05", 101.0)
        self.assertTrue(gate.state["halted"])

    def test_atomic_basket_and_prefix(self):
        config = PortfolioSpec.parse({**basket(), "risk_limits": {**LIMITS, "max_symbols": 1}})

        def run(data):
            return run_portfolio(market(data), config).history

        frame = returns(22)
        history = run(frame)
        self.assertTrue(
            any("max_symbols" in e.get("reasons", []) for p in history for e in p["risk_events"])
        )
        self.assertFalse(any(p["fills"] or p["pending_intent"] for p in history))
        assert_prefix_invariant(run, frame, [3, 6, 15])

    def test_daily_targets_and_fills_only_use_current_marks(self):
        config = forecast(risk_limits=LIMITS)
        config["sizing"]["value"] = 0.01

        def run(frame):
            return batch(frame, config).equity_curve.to_dict("records")

        self.assertTrue(any(p["pending_intent"] for p in run(daily_bars())))
        assert_prefix_invariant(run, daily_bars(), [2, 3, 6, 10])


class Sessions(unittest.TestCase):
    def setUp(self):
        init_db()
        self.db = get_session()
        self.addCleanup(self.db.close)
        self.client = app.test_client()
        user = register_user(self.db, f"{uuid4()}@example.com", "password")
        self.uid = user.id
        self.headers = {"Authorization": "Bearer " + create_token(user)}
        self.other = {
            "Authorization": "Bearer "
            + create_token(register_user(self.db, f"{uuid4()}@example.com", "password"))
        }
        self.enterContext(
            patch.dict(
                os.environ,
                BROKER_LIVE_ENABLED="1",
                BROKER_LIVE_ALLOWED_USERS=str(self.uid),
                KITE_API_KEY="fake",
                KITE_ACCESS_TOKEN="fake",
            )
        )
        self.enterContext(patch.object(paper, "require_session_storage"))
        self.enterContext(patch.object(paper, "live_bar_is_fresh", return_value=True))
        self.adapter = self.enterContext(patch.object(paper, "get_broker"))
        self.enterContext(patch("src.platform.ops.reconcile.require_account"))
        self.submit = self.enterContext(patch.object(paper, "submit_and_reconcile"))
        self.submit.return_value = OrderResult(True, "kite", "test", "open")

    def put(self, changes, version=0, **scope):
        return self.client.put(
            "/api/risk/limits", headers=self.headers, json={**scope, "version": version, "limits": changes}
        )

    def live(self, strategy=None):
        return paper.start_paper_session(
            self.db,
            self.uid,
            bars().iloc[:2],
            strategy or spec(),
            market_meta={
                "execution_mode": "live",
                "resolved_source": "live",
                "symbol": "RELIANCE",
                "confirm_live": True,
                "timeframe": "1d",
                "broker": "kite",
            },
        )

    def test_owner_scope_tightening_and_conflict(self):
        url = "/api/risk/limits"
        self.assertEqual(self.client.get(url).status_code, 401)
        self.assertEqual(self.client.get(url, headers=self.headers).json["effective"], PRESET)
        self.assertEqual(self.put(LIMITS).status_code, 200)
        self.assertEqual(self.put(LIMITS).status_code, 409)
        self.assertEqual(self.put({"daily_loss": -1}, 1).status_code, 400)
        portfolio = Portfolio(user_id=self.uid, name="abc", spec_json="{}")
        self.db.add(portfolio)
        self.db.commit()
        scope = {"scope": "portfolio", "scope_id": portfolio.id}
        self.assertEqual(self.put({"position": 0.25}, **scope).status_code, 200)
        for endpoint in ("limits", "events"):
            response = self.client.get("/api/risk/" + endpoint, headers=self.other, query_string=scope)
            self.assertEqual(response.status_code, 404)
        row = paper.start_paper_session(
            self.db,
            self.uid,
            daily_bars(),
            forecast(),
            portfolio_id=portfolio.id,
            market_meta={"dataset_timeframe": "1d"},
        )
        session = {"scope": "session", "scope_id": row.id}
        self.assertEqual(self.put({"position": 0.3}, **session).status_code, 400)
        self.assertEqual(self.put({"position": 0.2}, **session).status_code, 200)
        paper.step_paper_session(self.db, row, daily_bars(), bars=3)
        for linked in (session, scope):
            result = self.client.get("/api/risk/events", query_string=linked, headers=self.headers)
            self.assertEqual(result.json["events"][0]["detail"]["session_id"], row.id)
            self.assertEqual(
                self.client.get("/api/risk/events", query_string=linked, headers=self.other).status_code,
                404,
            )

    def test_changed_policy_cancels_pending_paper_entry(self):
        self.assertEqual(self.put(LIMITS).status_code, 200)
        config = forecast()
        config["sizing"]["value"] = 0.05
        frame = daily_bars()
        row = paper.start_paper_session(
            self.db, self.uid, frame, config, market_meta={"dataset_timeframe": "1d"}
        )
        view = paper.step_paper_session(self.db, row, frame, bars=2)
        self.assertTrue(view["pending_intent"])
        self.assertEqual(self.put({**LIMITS, "order_notional": 10}, 1).status_code, 200)
        view = paper.step_paper_session(self.db, row, frame)
        self.assertFalse(view["fills"])
        event = view["market_data"]["risk_events"][0]
        self.assertEqual(event["stage"], "execution")
        self.assertIn("order_notional", event["reasons"])

    def test_same_notional_block_before_broker(self):
        with self.assertRaisesRegex(ValueError, "explicit"):
            self.live()
        low = {**LIMITS, "order_notional": 100}
        self.assertEqual(self.put(low).status_code, 200)
        with self.assertRaisesRegex(ValueError, "capital mode"):
            self.live(spec(execution={"capital_mode": "fixed"}))
        live = self.live()
        replay = paper.start_paper_session(
            self.db, self.uid, bars(), spec(), market_meta={"dataset_timeframe": "5m"}
        )
        for row in (replay, live):
            view = paper.step_paper_session(self.db, row, bars().iloc[:3], bars=3)
            self.assertIsNone(view["position"])
            self.assertIn("order_notional", view["market_data"]["risk_events"][0]["reasons"])
        for config in (spec(risk_limits=low), forecast(risk_limits=low)):
            result = batch(daily_bars(), config)
            self.assertFalse(result.fills)
            self.assertTrue(
                any(
                    "order_notional" in row.get("reasons", [])
                    for events in result.equity_curve.risk_events
                    for row in events
                )
            )
        self.adapter.assert_not_called()
        self.submit.assert_not_called()

    def test_other_session_cannot_spend_inflight_reservation(self):
        self.put(LIMITS)
        first, second = self.live(), self.live()
        blocked = []

        def race(**kwargs):
            with get_session() as db:
                other = db.get(type(second), second.id)
                blocked.append(paper.step_paper_session(db, other, bars().iloc[:3]))
            return OrderResult(True, "kite", "test", "open")

        self.submit.side_effect = race
        view = paper.step_paper_session(self.db, first, bars().iloc[:3])
        self.assertTrue(view["pending_order"])
        self.assertIn("cash", blocked[0]["market_data"]["risk_events"][0]["reasons"])
        self.submit.assert_called_once()

    def test_limit_changed_between_reservation_and_submit(self):
        self.put(LIMITS)
        row = self.live()
        commit = paper.commit_owned_session

        def change(db, current, lease, values):
            commit(db, current, lease, values)
            if values["status"] == "stepping":
                settings(
                    db, self.uid, "account", 0, {"version": 1, "limits": {**LIMITS, "order_notional": 1}}
                )

        with patch.object(paper, "commit_owned_session", side_effect=change):
            result = paper.step_paper_session(self.db, row, bars().iloc[:3])
        self.assertEqual(result["market_data"]["risk_events"][0]["stage"], "execution")
        self.assertIsNone(result["pending_order"])
        self.submit.assert_not_called()
        self.adapter.assert_not_called()
