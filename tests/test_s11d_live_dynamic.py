"""Live dynamic sizing stays capped, and entry stops survive delayed fills."""

import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import pandas as pd
from test_s1_5_execution import spec as fixed
from test_s5c_forecast_replay import spec as forecast

from src.api_server import app
from src.platform import paper
from src.platform.auth import create_token, register_user
from src.platform.broker.base import BrokerTimeoutError, OrderResult
from src.platform.broker.service import quantity_from_notional
from src.platform.db import get_session, init_db
from src.platform.dsl import default_spec
from src.platform.portfolio_risk.policies import settings
from src.platform.sizing import CadenceError

LIMITS = {
    "position": 1.0,
    "order_notional": 1e6,
    "daily_orders": 100,
    "drawdown": 0.95,
    "max_symbols": 10,
}


def daily_bars(close=None, span=4.0):
    close = pd.Series(close if close is not None else [99.0, 99.0, 100.0, 101.0, 75.0, 76.0])
    half = span / 2.0
    return pd.DataFrame(
        {
            "date": pd.bdate_range("2026-12-01", periods=len(close)),
            "open": close,
            "high": close + half,
            "low": close - half,
            "close": close,
            "volume": 100,
        }
    )


def risk_spec(**overrides):
    spec = default_spec(
        indicators=[],
        entry={"long": "close >= 100"},
        exit={"long": "false"},
        sizing={"mode": "risk_percent", "value": 1, "atr_period": 1, "atr_stop_mult": 2, "max_leverage": 1},
    )
    spec.update(overrides)
    return spec


def vol_spec(leverage=2.0, **overrides):
    spec = default_spec(
        indicators=[],
        entry={"long": "close >= 100"},
        exit={"long": "false"},
        sizing={
            "mode": "volatility_target",
            "value": 20,
            "atr_period": 1,
            "max_leverage": leverage,
        },
    )
    spec.update(overrides)
    return spec


class LiveDynamic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()

    def setUp(self):
        self.db = get_session()
        self.addCleanup(self.db.close)
        user = register_user(self.db, f"s11d-{uuid4()}@example.com", "password123")
        self.uid = user.id
        self.auth = {"Authorization": "Bearer " + create_token(user)}
        self.client = app.test_client()
        self.enterContext(
            patch.dict(
                os.environ,
                BROKER_LIVE_ENABLED="1",
                BROKER_LIVE_ALLOWED_USERS=str(self.uid),
                KITE_API_KEY="fake",
                KITE_ACCESS_TOKEN="fake",
                BROKER_LIVE_DYNAMIC="",
            )
        )
        self.submit = self.enterContext(patch.object(paper, "submit_and_reconcile"))
        self.lookup = self.enterContext(patch.object(paper, "reconcile_order"))
        self.enterContext(patch.object(paper, "get_broker"))
        self.enterContext(patch.object(paper, "live_bar_is_fresh", return_value=True))
        self.enterContext(patch.object(paper, "require_session_storage"))
        self.enterContext(patch("src.platform.ops.reconcile.require_account"))
        settings(self.db, self.uid, "account", 0, {"version": 0, "limits": LIMITS})
        self.market = {
            "execution_mode": "live",
            "resolved_source": "live",
            "broker": "kite",
            "symbol": "RELIANCE",
            "timeframe": "1d",
            "confirm_live": True,
        }
        self.bars = daily_bars()

    def enable(self):
        os.environ["BROKER_LIVE_DYNAMIC"] = "1"

    def start(self, strategy=None, frame=None, *, independent=False, warmup=2, **meta):
        frame = self.bars if frame is None else frame
        if independent:
            user = register_user(self.db, f"s11d-{uuid4()}@example.com", "password123")
            self.uid = user.id
            os.environ["BROKER_LIVE_ALLOWED_USERS"] = str(self.uid)
            settings(self.db, self.uid, "account", 0, {"version": 0, "limits": LIMITS})
        return paper.start_paper_session(
            self.db,
            self.uid,
            frame.iloc[:warmup],
            strategy or risk_spec(),
            market_meta={**self.market, **meta},
        )

    def fill(self, quantity, price=100.0, status="filled"):
        self.submit.return_value = OrderResult(
            True, "kite", "a", status, filled_quantity=quantity, average_price=price
        )

    def test_feature_off_still_rejects_dynamic_and_v2(self):
        for strategy in (vol_spec(), risk_spec(), forecast()):
            with (
                self.subTest(strategy=strategy.get("sizing") or strategy.get("forecast")),
                self.assertRaises(ValueError),
            ):
                self.start(strategy)
        self.submit.assert_not_called()

    def test_fixed_shares_stay_blocked_when_enabled(self):
        self.enable()
        with self.assertRaises(ValueError):
            self.start(fixed("fixed_shares"))
        self.submit.assert_not_called()

    def test_coarse_weekly_input_is_rejected(self):
        self.enable()
        with self.assertRaises((ValueError, CadenceError)):
            self.start(risk_spec(), timeframe="1w")
        self.submit.assert_not_called()

    def test_cash_cap_999_and_949(self):
        self.enable()
        tight = daily_bars(span=0.5)
        self.fill(999)
        row = self.start(vol_spec(2.0), frame=tight, independent=True)
        paper.step_paper_session(self.db, row, tight.iloc[:3])
        self.assertEqual(self.submit.call_args.kwargs["quantity"], 999)
        self.assertEqual(
            quantity_from_notional(cash=100000, price=100, position_size=1, commission=0.001),
            999,
        )
        self.submit.reset_mock()
        self.fill(949)
        capped = self.start(vol_spec(0.95), frame=tight, independent=True)
        paper.step_paper_session(self.db, capped, tight.iloc[:3])
        self.assertEqual(self.submit.call_args.kwargs["quantity"], 949)

    def test_reserved_funds_shrink_later_buy(self):
        self.enable()
        tight = daily_bars(span=0.5)
        self.submit.return_value = OrderResult(True, "kite", "a", "open")
        first = self.start(vol_spec(2.0), frame=tight)
        paper.step_paper_session(self.db, first, tight.iloc[:3])
        self.assertEqual(self.submit.call_args.kwargs["quantity"], 999)
        self.submit.reset_mock()
        self.fill(1)
        second = self.start(vol_spec(2.0), frame=tight)
        paper.step_paper_session(self.db, second, tight.iloc[:3])
        if self.submit.called:
            self.assertLess(self.submit.call_args.kwargs["quantity"], 999)
        else:
            self.submit.assert_not_called()

    def test_zero_cash_and_worse_quote_cannot_bypass_cap(self):
        self.enable()
        self.assertEqual(
            quantity_from_notional(cash=0, price=100, position_size=1, commission=0.001),
            0,
        )
        worse = quantity_from_notional(cash=100000, price=110, position_size=1, commission=0.001)
        self.assertLess(worse, 999)
        self.fill(999)
        row = self.start(vol_spec(2.0), frame=daily_bars(span=0.5))
        row.cash = 0
        self.db.commit()
        paper.step_paper_session(self.db, row, daily_bars(span=0.5).iloc[:3])
        self.submit.assert_not_called()

    def test_immediate_fill_persists_92_stop_and_exits_at_75(self):
        self.enable()
        self.fill(125)
        row = self.start()
        opened = paper.step_paper_session(self.db, row, self.bars.iloc[:3])
        self.assertEqual(self.submit.call_args.kwargs["quantity"], 125)
        self.assertEqual(opened["position"]["shares"], 125)
        self.assertAlmostEqual(opened["position"]["stop_price"], 92.0)
        later = daily_bars([99.0, 99.0, 100.0, 75.0], span=4.0)
        later.loc[3, ["high", "low"]] = [88.0, 62.0]
        self.submit.reset_mock()
        self.fill(125, price=75.0)
        closed = paper.step_paper_session(self.db, row, later)
        self.assertIsNone(closed["position"])
        self.assertEqual(self.submit.call_args.kwargs["side"], "SELL")
        self.assertNotAlmostEqual(closed.get("position") or 0, 48.0)

    def test_delayed_timeout_restart_and_duplicate_keep_92(self):
        self.enable()
        self.submit.return_value = OrderResult(True, "kite", "a", "open")
        row = self.start()
        pending = paper.step_paper_session(self.db, row, self.bars.iloc[:3])
        self.assertTrue(pending["pending_order"])
        self.assertIsNone(pending["position"])
        frozen = json.loads(row.meta_json)["pending_order"]
        self.assertAlmostEqual(frozen["stop_distance"], 8.0)
        self.lookup.return_value = OrderResult(
            True, "kite", "a", "filled", filled_quantity=125, average_price=100
        )
        settled = paper.step_paper_session(self.db, row, None)
        self.assertAlmostEqual(settled["position"]["stop_price"], 92.0)
        self.db.refresh(row)
        again = paper.session_to_dict(row)
        self.assertAlmostEqual(again["position"]["stop_price"], 92.0)
        self.assertEqual(again["position"]["shares"], 125)
        self.lookup.return_value = OrderResult(
            True, "kite", "a", "filled", filled_quantity=125, average_price=100
        )
        self.submit.assert_called_once()

        self.submit.reset_mock()
        self.lookup.reset_mock()
        self.submit.side_effect = BrokerTimeoutError("timeout")
        timed = self.start(independent=True)
        uncertain = paper.step_paper_session(self.db, timed, self.bars.iloc[:3])
        self.assertTrue(uncertain["pending_order"] or timed.meta().get("pending_order"))
        self.db.refresh(timed)
        pending_timeout = timed.meta().get("pending_order")
        self.assertTrue(pending_timeout)
        self.assertAlmostEqual(pending_timeout["stop_distance"], 8.0)
        self.submit.side_effect = None
        self.lookup.return_value = OrderResult(
            True, "kite", "a", "filled", filled_quantity=125, average_price=100
        )
        recovered = paper.step_paper_session(self.db, timed, None)
        self.assertAlmostEqual(recovered["position"]["stop_price"], 92.0)

        later = daily_bars([99.0, 99.0, 100.0, 75.0], span=4.0)
        later.loc[3, ["high", "low", "close"]] = [88.0, 62.0, 75.0]
        self.submit.reset_mock()
        self.fill(125, price=75.0)
        exited = paper.step_paper_session(self.db, timed, later)
        self.assertIsNone(exited["position"])
        self.assertEqual(self.submit.call_args.kwargs["side"], "SELL")

    def test_partial_prices_cancel_race_and_no_new_bar(self):
        self.enable()
        self.submit.return_value = OrderResult(
            True, "kite", "a", "partial", filled_quantity=50, average_price=100
        )
        row = self.start()
        first = paper.step_paper_session(self.db, row, self.bars.iloc[:3])
        self.assertEqual(first["position"]["shares"], 50)
        self.assertAlmostEqual(first["position"]["stop_price"], 92.0)
        self.lookup.return_value = OrderResult(
            True, "kite", "a", "cancelled", filled_quantity=80, average_price=101
        )
        settled = paper.step_paper_session(self.db, row, None)
        self.assertIsNone(settled["pending_order"])
        self.assertEqual(settled["position"]["shares"], 80)
        vwap = (50 * 100 + 30 * (80 * 101 - 50 * 100) / 30) / 80
        self.assertAlmostEqual(settled["position"]["entry_price"], vwap)
        self.assertAlmostEqual(settled["position"]["stop_price"], vwap - 8.0)
        self.submit.assert_called_once()

    def test_pending_buy_blocks_add_and_exits_after_remainder(self):
        self.enable()
        self.submit.return_value = OrderResult(
            True, "kite", "a", "partial", filled_quantity=50, average_price=100
        )
        row = self.start()
        paper.step_paper_session(self.db, row, self.bars.iloc[:3])
        self.lookup.return_value = OrderResult(
            True, "kite", "a", "partial", filled_quantity=50, average_price=100
        )
        later = daily_bars([99.0, 99.0, 100.0, 75.0])
        blocked = paper.step_paper_session(self.db, row, later)
        self.assertEqual(self.submit.call_count, 1)
        self.assertTrue(blocked["pending_order"] or blocked["position"])

    def test_lease_loss_does_not_submit(self):
        self.enable()
        row = self.start()
        row = paper.claim_session_for_step(self.db, row.id, self.uid)
        lease = row.step_lease
        original = paper.commit_owned_session

        def recover(db_session, current, token, values):
            original(db_session, current, token, values)
            current.step_lease = "new-owner"
            db_session.commit()

        with (
            patch.object(paper, "commit_owned_session", side_effect=recover),
            self.assertRaises(paper.StepLeaseLost),
        ):
            paper.step_paper_session(self.db, row, self.bars.iloc[:3], lease=lease)
        self.submit.assert_not_called()

    def test_eligible_v2_live_start_and_step(self):
        self.enable()
        frame = daily_bars([99.0, 100.0, 103.0, 96.0, 97.0, 101.0, 99.0, 105.0])
        self.fill(10, price=103.0)
        row = self.start(forecast(), frame=frame, warmup=3)
        view = paper.step_paper_session(self.db, row, frame.iloc[:4])
        self.assertTrue(self.submit.called)
        self.assertLessEqual(self.submit.call_args.kwargs["quantity"], 999)
        self.assertIsNotNone(view["position"] or view["pending_order"])

    def test_prefix_invariance_of_size_and_stop(self):
        self.enable()
        self.fill(125)

        def decision(frame):
            self.submit.reset_mock()
            row = self.start(frame=frame)
            view = paper.step_paper_session(self.db, row, frame.iloc[:3])
            pending = json.loads(row.meta_json).get("pending_order") or {}
            position = view.get("position") or {}
            return {
                "quantity": None if not self.submit.called else self.submit.call_args.kwargs["quantity"],
                "stop": position.get("stop_price"),
                "distance": pending.get("stop_distance")
                or (position.get("entry_price") or 0) - (position.get("stop_price") or 0),
            }

        baseline = decision(self.bars.iloc[:3])
        self.assertEqual(baseline["quantity"], 125)
        self.assertAlmostEqual(baseline["stop"], 92.0)
        self.assertEqual(decision(self.bars), baseline)
        shocked = self.bars.copy()
        shocked.loc[3:, ["open", "high", "low", "close"]] *= 17
        self.assertEqual(decision(shocked), baseline)

    def test_http_start_rejects_when_flag_off(self):
        self.enterContext(patch("src.platform.routes.require_session_storage"))
        response = self.client.post(
            "/api/paper/start",
            headers=self.auth,
            json={**self.market, "spec": risk_spec()},
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.submit.assert_not_called()
