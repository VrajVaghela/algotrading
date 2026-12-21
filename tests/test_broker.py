"""Tests for broker paper→live order path (mocked HTTP)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from unittest.mock import MagicMock, patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp()}/broker-test.db"
os.environ["JWT_SECRET"] = "unit-test-jwt-secret-not-for-production"
os.environ.pop("BROKER_LIVE_ENABLED", None)
os.environ.pop("BROKER_EXECUTION_MODE", None)
os.environ.pop("BROKER_PROVIDER", None)
os.environ.pop("BROKER_LIVE_ALLOWED_USERS", None)
os.environ.pop("KITE_API_KEY", None)
os.environ.pop("KITE_ACCESS_TOKEN", None)
os.environ.pop("ANGEL_API_KEY", None)
os.environ.pop("ANGEL_JWT_TOKEN", None)

from src.platform.broker.angel import AngelBrokerAdapter
from src.platform.broker.base import BrokerError, BrokerTimeoutError, OrderRequest, OrderResult
from src.platform.broker.factory import (
    choose_broker,
    default_execution_mode,
    live_enabled,
    parse_confirm_live,
    require_live_allowed,
)
from src.platform.broker.kite import KiteBrokerAdapter
from src.platform.broker.service import broker_status, place_market_order, quantity_from_notional
from src.platform.db import PaperSession, get_session, init_db
from src.platform.auth import register_user
from src.platform.portfolio_risk.policies import settings
from src.platform.dsl import default_spec, validate_spec
from src.platform.library import builtin_strategies
from src.platform.marketdata.angel import AngelIndiaAdapter
from src.platform.marketdata.angel_instrument import clear_angel_instrument_cache
from src.platform.marketdata.base import MarketDataError
from src.platform.paper import (
    claim_session_for_step,
    start_paper_session,
    step_paper_session,
)


def _completed_end() -> pd.Timestamp:
    now = pd.Timestamp.now(tz="Asia/Kolkata").tz_localize(None).normalize()
    day = now - pd.Timedelta(days=1)
    while int(day.weekday()) >= 5:
        day -= pd.Timedelta(days=1)
    return day


def _ohlcv(n: int = 40, end: Optional[pd.Timestamp] = None, start: Optional[str] = None) -> pd.DataFrame:
    if start:
        dates = pd.date_range(start, periods=n, freq="B")
    else:
        dates = pd.bdate_range(end=end or _completed_end(), periods=n)
    close = pd.Series([100 + i * 0.5 for i in range(n)], dtype=float)
    return pd.DataFrame(
        {
            "date": dates,
            "open": close - 0.2,
            "high": close + 0.5,
            "low": close - 0.5,
            "close": close,
            "volume": 10000,
        }
    )


def _prior_completed(end: Optional[pd.Timestamp] = None) -> pd.Timestamp:
    day = (end or _completed_end()) - pd.Timedelta(days=1)
    while int(day.weekday()) >= 5:
        day -= pd.Timedelta(days=1)
    return day


def _weekday_back(steps: int) -> pd.Timestamp:
    day = _completed_end()
    for _ in range(steps):
        day = _prior_completed(day)
    return day


def _always_buy_spec():
    return validate_spec(
        default_spec(
            name="AlwaysBuy",
            indicators=[{"id": "sma_fast", "type": "sma", "params": {"period": 2}}],
            entry={"long": "close > 0"},
            exit={"long": "false"},
        )
    )


class _User:
    def __init__(self, email="live@example.com", uid=1):
        self.email = email
        self.id = uid


class TestSafetyGates(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("BROKER_LIVE_ENABLED", None)
        os.environ.pop("BROKER_EXECUTION_MODE", None)
        os.environ.pop("BROKER_LIVE_ALLOWED_USERS", None)
        os.environ.pop("KITE_API_KEY", None)
        os.environ.pop("KITE_ACCESS_TOKEN", None)

    def test_paper_is_default(self):
        self.assertFalse(live_enabled())
        self.assertEqual(default_execution_mode(), "paper")

    def test_confirm_live_strict_boolean(self):
        self.assertTrue(parse_confirm_live(True))
        self.assertFalse(parse_confirm_live("true"))
        self.assertFalse(parse_confirm_live(1))
        self.assertFalse(parse_confirm_live("yes"))

    def test_live_requires_confirm_env_and_allowlist(self):
        user = _User()
        with self.assertRaises(BrokerError):
            require_live_allowed(execution_mode="live", confirm_live=False, user=user)
        with self.assertRaises(BrokerError):
            require_live_allowed(execution_mode="live", confirm_live="true", user=user)
        with self.assertRaises(BrokerError):
            require_live_allowed(execution_mode="live", confirm_live=True, user=user)
        os.environ["BROKER_LIVE_ENABLED"] = "1"
        os.environ["KITE_API_KEY"] = "k"
        os.environ["KITE_ACCESS_TOKEN"] = "t"
        with self.assertRaises(BrokerError):
            require_live_allowed(execution_mode="live", confirm_live=True, user=user)
        os.environ["BROKER_LIVE_ALLOWED_USERS"] = "live@example.com"
        with self.assertRaises(BrokerError):
            require_live_allowed(execution_mode="live", confirm_live=True, user=user)
        os.environ["BROKER_LIVE_ALLOWED_USERS"] = "1"
        require_live_allowed(execution_mode="live", confirm_live=True, user=user)
        self.assertEqual(choose_broker(), "kite")

    def test_kill_switch_blocks_submission(self):
        os.environ["KITE_API_KEY"] = "k"
        os.environ["KITE_ACCESS_TOKEN"] = "t"
        with self.assertRaises(BrokerError):
            place_market_order(symbol="RELIANCE", side="BUY", quantity=1, broker="kite")

    def test_broker_status_hides_secrets_and_stays_passive(self):
        os.environ["KITE_API_KEY"] = "secret-key"
        os.environ["KITE_ACCESS_TOKEN"] = "secret-token"
        with patch("src.platform.broker.service.get_broker") as mock_get:
            status = broker_status(probe=False)
            mock_get.assert_not_called()
        blob = json.dumps(status)
        self.assertNotIn("secret-key", blob)
        self.assertNotIn("secret-token", blob)
        self.assertTrue(status["paper_is_default"])
        kite = next(b for b in status["brokers"] if b["id"] == "kite")
        self.assertTrue(kite["ready"])
        self.assertNotIn("health", kite)


class TestQuantity(unittest.TestCase):
    def test_whole_shares(self):
        self.assertEqual(quantity_from_notional(cash=100000, price=2500, position_size=0.95), 37)
        self.assertEqual(quantity_from_notional(cash=100, price=2500), 0)


class TestKiteOrders(unittest.TestCase):
    def setUp(self):
        os.environ["KITE_API_KEY"] = "key"
        os.environ["KITE_ACCESS_TOKEN"] = "token"

    def tearDown(self):
        os.environ.pop("KITE_API_KEY", None)
        os.environ.pop("KITE_ACCESS_TOKEN", None)

    @patch("requests.post")
    def test_place_market_order_is_ack_not_fill(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b'{"status":"success","data":{"order_id":"12345"}}'
        mock_resp.json.return_value = {"status": "success", "data": {"order_id": "12345"}}
        mock_resp.text = ""
        mock_post.return_value = mock_resp

        adapter = KiteBrokerAdapter()
        result = adapter.place_order(
            OrderRequest(symbol="RELIANCE", side="BUY", quantity=1, order_type="MARKET")
        )
        self.assertTrue(result.success)
        self.assertEqual(result.order_id, "12345")
        self.assertEqual(result.status, "placed")
        self.assertEqual(result.filled_quantity, 0)

    @patch("requests.get")
    def test_reconcile_complete_fill(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b"{}"
        mock_resp.json.return_value = {
            "status": "success",
            "data": [
                {
                    "order_id": "12345",
                    "status": "COMPLETE",
                    "filled_quantity": 3,
                    "quantity": 3,
                    "average_price": 101.5,
                }
            ],
        }
        mock_get.return_value = mock_resp
        result = KiteBrokerAdapter().get_order("12345")
        self.assertTrue(result.is_filled())
        self.assertEqual(result.filled_quantity, 3)
        self.assertEqual(result.average_price, 101.5)


class TestAngelSymbolMatch(unittest.TestCase):
    def setUp(self):
        os.environ["ANGEL_API_KEY"] = "akey"
        os.environ["ANGEL_JWT_TOKEN"] = "jwt"
        clear_angel_instrument_cache()

    def tearDown(self):
        os.environ.pop("ANGEL_API_KEY", None)
        os.environ.pop("ANGEL_JWT_TOKEN", None)
        os.environ.pop("ANGEL_SYMBOL_TOKEN", None)
        clear_angel_instrument_cache()

    @patch("requests.post")
    def test_rejects_prefix_collision(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b"{}"
        mock_resp.json.return_value = {
            "status": True,
            "data": [
                {"exchange": "NSE", "tradingsymbol": "RELIANCEPP-EQ", "symboltoken": "999"},
                {"exchange": "NSE", "tradingsymbol": "RELIANCE-EQ", "symboltoken": "2885"},
            ],
        }
        mock_post.return_value = mock_resp
        exchange, trading, token = AngelBrokerAdapter()._resolve_token("RELIANCE")
        self.assertEqual(exchange, "NSE")
        self.assertEqual(trading, "RELIANCE-EQ")
        self.assertEqual(token, "2885")

    @patch("requests.post")
    def test_no_exact_match_raises(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b"{}"
        mock_resp.json.return_value = {
            "status": True,
            "data": [{"exchange": "NSE", "tradingsymbol": "RELIANCEPP-EQ", "symboltoken": "999"}],
        }
        mock_post.return_value = mock_resp
        with self.assertRaises(BrokerError):
            AngelBrokerAdapter()._resolve_token("RELIANCE")

    @patch("requests.post")
    def test_marketdata_rejects_prefix_collision(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b"{}"
        mock_resp.json.return_value = {
            "status": True,
            "data": [
                {"exchange": "NSE", "tradingsymbol": "RELIANCEPP-EQ", "symboltoken": "999"},
                {"exchange": "NSE", "tradingsymbol": "RELIANCE-EQ", "symboltoken": "2885"},
            ],
        }
        mock_post.return_value = mock_resp
        exchange, token = AngelIndiaAdapter()._resolve_token("RELIANCE")
        self.assertEqual(exchange, "NSE")
        self.assertEqual(token, "2885")

    @patch("requests.post")
    def test_override_must_match_verified_token(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b"{}"
        mock_resp.json.return_value = {
            "status": True,
            "data": [{"exchange": "NSE", "tradingsymbol": "RELIANCE-EQ", "symboltoken": "2885"}],
        }
        mock_post.return_value = mock_resp
        os.environ["ANGEL_SYMBOL_TOKEN"] = "999"
        with self.assertRaises(BrokerError):
            AngelBrokerAdapter()._resolve_token("RELIANCE")
        with self.assertRaises(MarketDataError):
            AngelIndiaAdapter()._resolve_token("RELIANCE")
        os.environ["ANGEL_SYMBOL_TOKEN"] = "2885"
        clear_angel_instrument_cache()
        _ex, trading, token = AngelBrokerAdapter()._resolve_token("RELIANCE")
        self.assertEqual(trading, "RELIANCE-EQ")
        self.assertEqual(token, "2885")

    def test_cancelled_after_partial_is_terminal(self):
        from src.platform.broker.angel import _angel_status
        from src.platform.broker.kite import _map_kite_status

        self.assertEqual(_map_kite_status("CANCELLED", filled=2, qty=5), "cancelled")
        self.assertEqual(_angel_status("cancelled", filled=2, qty=5), "cancelled")
        result = OrderResult(success=True, broker="kite", status="cancelled", filled_quantity=2)
        self.assertTrue(result.is_terminal())


def allow_fixture_orders(db, uid):
    settings(db,uid,"account",0,{"version":0,"limits":{
        "position":1, "order_notional":1e7, "daily_orders":100, "max_symbols":10, "drawdown":.95,
    }})


class TestLivePaperSession(unittest.TestCase):
    def setUp(self):
        # Exercise live state transitions on an isolated DB, never a real broker.
        self.enterContext(patch("src.platform.ops.reconcile.require_account"))
        self.enterContext(patch("src.platform.paper.require_session_storage"))
        self.enterContext(patch("src.platform.routes.require_session_storage"))
        init_db()
        self.db = get_session()
        email = f"broker-{id(self)}-{os.getpid()}@example.com"
        self.user = register_user(self.db, email, "password123")
        allow_fixture_orders(self.db,self.user.id)
        os.environ["BROKER_LIVE_ENABLED"] = "1"
        os.environ["BROKER_LIVE_ALLOWED_USERS"] = str(self.user.id)
        os.environ["KITE_API_KEY"] = "key"
        os.environ["KITE_ACCESS_TOKEN"] = "token"

    def tearDown(self):
        self.db.close()
        os.environ.pop("BROKER_LIVE_ENABLED", None)
        os.environ.pop("BROKER_LIVE_ALLOWED_USERS", None)
        os.environ.pop("KITE_API_KEY", None)
        os.environ.pop("KITE_ACCESS_TOKEN", None)

    def test_csv_replay_rejected_for_live_start(self):
        df = _ohlcv(10)
        with self.assertRaises(BrokerError):
            start_paper_session(
                self.db,
                user_id=self.user.id,
                df=df,
                spec=_always_buy_spec(),
                market_meta={
                    "execution_mode": "live", "confirm_live": True,
                    "broker": "kite",
                    "symbol": "RELIANCE",
                    "resolved_source": "csv",
                },
            )

    @patch("src.platform.paper.get_broker")
    @patch("src.platform.paper.submit_and_reconcile")
    def test_live_warmup_does_not_trade_historical_bars(self, mock_submit, mock_broker):
        mock_broker.return_value = MagicMock()
        df = _ohlcv(30, end=_prior_completed())
        session = start_paper_session(
            self.db,
            user_id=self.user.id,
            df=df,
            spec=_always_buy_spec(),
            market_meta={
                "execution_mode": "live", "confirm_live": True,
                "broker": "kite",
                "symbol": "RELIANCE",
                "resolved_source": "live",
                "timeframe": "1d",
            },
        )
        self.assertEqual(session.bar_index, len(df))
        out = step_paper_session(self.db, session, df, bars=10, exhaust_completes=False)
        mock_submit.assert_not_called()
        self.assertTrue(out.get("waiting_for_bar"))

    @patch("src.platform.paper.get_broker")
    @patch("src.platform.paper.submit_and_reconcile")
    def test_live_step_places_order_on_fresh_bar(self, mock_submit, mock_broker):
        mock_broker.return_value = MagicMock()
        mock_submit.return_value = OrderResult(
            success=True,
            broker="kite",
            order_id="ORD-1",
            status="filled",
            message="ok",
            filled_quantity=5,
            average_price=115.0,
        )
        df = _ohlcv(30, end=_prior_completed())
        session = start_paper_session(
            self.db,
            user_id=self.user.id,
            df=df,
            spec=_always_buy_spec(),
            market_meta={
                "execution_mode": "live", "confirm_live": True,
                "broker": "kite",
                "symbol": "RELIANCE",
                "resolved_source": "live",
                "timeframe": "1d",
            },
        )
        df2 = _ohlcv(30, end=_completed_end())
        out = step_paper_session(self.db, session, df2, bars=1, exhaust_completes=False)
        self.assertEqual(out["execution_mode"], "live")
        self.assertTrue(mock_submit.called, "expected a live BUY on the new completed bar")
        kwargs = mock_submit.call_args.kwargs
        self.assertEqual(kwargs["side"], "BUY")
        self.assertEqual(kwargs["broker"], "kite")
        self.assertGreaterEqual(kwargs["quantity"], 1)
        self.assertTrue(any(f.get("broker", {}).get("order_id") == "ORD-1" for f in out["fills"]))
        self.assertIsNotNone(out["position"])
        self.assertEqual(int(out["position"]["shares"]), 5)

    @patch("src.platform.paper.get_broker")
    @patch("src.platform.paper.submit_and_reconcile")
    def test_ack_without_fill_does_not_open_position(self, mock_submit, mock_broker):
        mock_broker.return_value = MagicMock()
        mock_submit.return_value = OrderResult(
            success=True,
            broker="kite",
            order_id="ORD-OPEN",
            status="open",
            filled_quantity=0,
        )
        df = _ohlcv(20, end=_prior_completed())
        session = start_paper_session(
            self.db,
            user_id=self.user.id,
            df=df,
            spec=_always_buy_spec(),
            market_meta={
                "execution_mode": "live", "confirm_live": True,
                "broker": "kite",
                "symbol": "RELIANCE",
                "resolved_source": "live",
            },
        )
        out = step_paper_session(self.db, session, _ohlcv(20, end=_completed_end()), exhaust_completes=False)
        self.assertIsNone(out["position"])
        self.assertTrue(any(f.get("action") == "BROKER_PENDING" for f in out["fills"]))

    @patch("src.platform.paper.get_broker")
    @patch("src.platform.paper.reconcile_order")
    @patch("src.platform.paper.submit_and_reconcile")
    def test_timeout_does_not_resubmit(self, mock_submit, mock_recon, mock_broker):
        mock_broker.return_value = MagicMock()
        mock_submit.side_effect = BrokerTimeoutError("timed out")
        mock_recon.return_value = OrderResult(
            success=True,
            broker="kite",
            order_id="ORD-T",
            status="open",
            filled_quantity=0,
        )
        df = _ohlcv(20, end=_prior_completed())
        session = start_paper_session(
            self.db,
            user_id=self.user.id,
            df=df,
            spec=_always_buy_spec(),
            market_meta={
                "execution_mode": "live", "confirm_live": True,
                "broker": "kite",
                "symbol": "RELIANCE",
                "resolved_source": "live",
            },
        )
        fresh = _ohlcv(20, end=_completed_end())
        step_paper_session(self.db, session, fresh, exhaust_completes=False)
        self.db.refresh(session)
        mock_submit.reset_mock()
        step_paper_session(self.db, session, fresh, exhaust_completes=False)
        mock_submit.assert_not_called()
        self.assertTrue(mock_recon.called)

    @patch("src.platform.paper.get_broker")
    @patch("src.platform.paper.submit_and_reconcile")
    def test_stop_loss_places_live_exit(self, mock_submit, mock_broker):
        mock_broker.return_value = MagicMock()
        mock_submit.return_value = OrderResult(
            success=True,
            broker="kite",
            order_id="ORD-SL",
            status="filled",
            filled_quantity=2,
            average_price=100.0,
        )
        spec = validate_spec(
            default_spec(
                name="RiskBuy",
                indicators=[{"id": "sma_fast", "type": "sma", "params": {"period": 2}}],
                entry={"long": "close > 0"},
                exit={"long": "false"},
                constraints={"allow_short": False, "stop_loss_pct": 1.0, "session": "NSE"},
            )
        )
        df = _ohlcv(20, end=_weekday_back(2))
        session = start_paper_session(
            self.db,
            user_id=self.user.id,
            df=df,
            spec=spec,
            market_meta={
                "execution_mode": "live", "confirm_live": True,
                "broker": "kite",
                "symbol": "RELIANCE",
                "resolved_source": "live",
            },
        )
        # Open a live position on the first fresh bar.
        step_paper_session(self.db, session, _ohlcv(20, end=_weekday_back(1)), exhaust_completes=False)
        self.db.refresh(session)
        self.assertIsNotNone(json.loads(session.position_json))
        # Next completed bar drops more than 1% from entry (~110).
        drop = _ohlcv(20, end=_completed_end())
        drop.loc[drop.index[-1], "close"] = 90.0
        drop.loc[drop.index[-1], "low"] = 89.0
        mock_submit.reset_mock()
        mock_submit.return_value = OrderResult(
            success=True,
            broker="kite",
            order_id="ORD-SL2",
            status="filled",
            filled_quantity=2,
            average_price=90.0,
        )
        out = step_paper_session(self.db, session, drop, exhaust_completes=False)
        self.assertTrue(mock_submit.called)
        self.assertEqual(mock_submit.call_args.kwargs["side"], "SELL")
        self.assertTrue(any(f.get("action") == "STOP_LOSS" for f in out["fills"]))

    def test_paper_mode_does_not_call_broker(self):
        with patch("src.platform.paper.submit_and_reconcile") as mock_submit:
            builtins = builtin_strategies()
            spec = builtins[0]["spec"] if builtins else validate_spec(default_spec())
            df = _ohlcv(40)
            session = start_paper_session(
                self.db,
                user_id=self.user.id,
                df=df,
                spec=spec,
                market_meta={"execution_mode": "paper", "symbol": "RELIANCE"},
            )
            step_paper_session(self.db, session, df, bars=20)
            mock_submit.assert_not_called()

    def test_kill_switch_blocks_existing_live_session_step(self):
        df = _ohlcv(12, end=_prior_completed())
        session = start_paper_session(
            self.db,
            user_id=self.user.id,
            df=df,
            spec=_always_buy_spec(),
            market_meta={
                "execution_mode": "live", "confirm_live": True,
                "broker": "kite",
                "symbol": "RELIANCE",
                "resolved_source": "live",
            },
        )
        os.environ.pop("BROKER_LIVE_ENABLED", None)
        with self.assertRaises(BrokerError):
            step_paper_session(self.db, session, _ohlcv(12, end=_completed_end()), exhaust_completes=False)

    @patch("src.platform.paper.get_broker")
    @patch("src.platform.paper.submit_and_reconcile")
    def test_rolling_window_trades_newer_completed_bar(self, mock_submit, mock_broker):
        mock_broker.return_value = MagicMock()
        mock_submit.return_value = OrderResult(
            success=True, broker="kite", order_id="ORD-ROLL", status="filled",
            filled_quantity=3, average_price=115.0,
        )
        start_df = _ohlcv(30, end=_prior_completed())
        session = start_paper_session(
            self.db, user_id=self.user.id, df=start_df, spec=_always_buy_spec(),
            market_meta={"execution_mode": "live", "confirm_live": True, "broker": "kite", "symbol": "RELIANCE", "resolved_source": "live"},
        )
        rolled = _ohlcv(30, end=_completed_end())
        self.assertEqual(len(rolled), len(start_df))
        out = step_paper_session(self.db, session, rolled, exhaust_completes=False)
        self.assertTrue(mock_submit.called)
        self.assertIsNotNone(out["position"])

    @patch("src.platform.paper.get_broker")
    @patch("src.platform.paper.submit_and_reconcile")
    def test_stale_appended_bar_does_not_trade(self, mock_submit, mock_broker):
        mock_broker.return_value = MagicMock()
        start_df = _ohlcv(20, end=_prior_completed())
        session = start_paper_session(
            self.db, user_id=self.user.id, df=start_df, spec=_always_buy_spec(),
            market_meta={"execution_mode": "live", "confirm_live": True, "broker": "kite", "symbol": "RELIANCE", "resolved_source": "live"},
        )
        stale = start_df.copy()
        extra = stale.iloc[[-1]].copy()
        extra["date"] = pd.Timestamp("2020-01-02")
        stale = pd.concat([stale, extra], ignore_index=True)
        out = step_paper_session(self.db, session, stale, exhaust_completes=False)
        mock_submit.assert_not_called()
        self.assertTrue(out.get("waiting_for_bar"))
        self.assertIsNone(out["position"])

    @patch("src.platform.paper.get_broker")
    @patch("src.platform.paper.submit_and_reconcile")
    def test_flat_drawdown_halts_new_buys(self, mock_submit, mock_broker):
        mock_broker.return_value = MagicMock()
        spec = validate_spec(
            default_spec(
                name="DDBuy",
                indicators=[{"id": "sma_fast", "type": "sma", "params": {"period": 2}}],
                entry={"long": "close > 0"},
                exit={"long": "false"},
                constraints={"allow_short": False, "max_drawdown_pct": 5.0, "session": "NSE"},
            )
        )
        df = _ohlcv(20, end=_prior_completed())
        session = start_paper_session(
            self.db, user_id=self.user.id, df=df, spec=spec, initial_capital=100000.0,
            market_meta={"execution_mode": "live", "confirm_live": True, "broker": "kite", "symbol": "RELIANCE", "resolved_source": "live"},
        )
        session.cash = 90000.0
        session.equity = 90000.0
        self.db.commit()
        out = step_paper_session(self.db, session, _ohlcv(20, end=_completed_end()), exhaust_completes=False)
        mock_submit.assert_not_called()
        self.assertIsNone(out["position"])
        self.db.refresh(session)
        self.assertTrue(session.meta().get("halted"))

    @patch("src.platform.paper.get_broker")
    @patch("src.platform.paper.reconcile_order")
    @patch("src.platform.paper.submit_and_reconcile")
    def test_cumulative_fills_apply_delta_only(self, mock_submit, mock_recon, mock_broker):
        mock_broker.return_value = MagicMock()
        mock_submit.return_value = OrderResult(
            success=True, broker="kite", order_id="ORD-P", status="partial",
            filled_quantity=2, average_price=110.0,
        )
        df = _ohlcv(20, end=_prior_completed())
        session = start_paper_session(
            self.db, user_id=self.user.id, df=df, spec=_always_buy_spec(),
            market_meta={"execution_mode": "live", "confirm_live": True, "broker": "kite", "symbol": "RELIANCE", "resolved_source": "live"},
        )
        fresh = _ohlcv(20, end=_completed_end())
        out = step_paper_session(self.db, session, fresh, exhaust_completes=False)
        self.assertEqual(int(out["position"]["shares"]), 2)
        mock_recon.return_value = OrderResult(
            success=True, broker="kite", order_id="ORD-P", status="filled",
            filled_quantity=5, average_price=110.0,
        )
        self.db.refresh(session)
        out = step_paper_session(self.db, session, fresh, exhaust_completes=False)
        self.assertEqual(int(out["position"]["shares"]), 5)
        self.assertIsNone(session.meta().get("pending_order"))

    @patch("src.platform.paper.get_broker")
    @patch("src.platform.paper.reconcile_order")
    @patch("src.platform.paper.submit_and_reconcile")
    def test_stale_stepping_recovers_without_resubmit(self, mock_submit, mock_recon, mock_broker):
        mock_broker.return_value = MagicMock()
        mock_submit.return_value = OrderResult(
            success=True, broker="kite", order_id="ORD-C", status="filled",
            filled_quantity=4, average_price=111.0,
        )
        df = _ohlcv(20, end=_prior_completed())
        session = start_paper_session(
            self.db, user_id=self.user.id, df=df, spec=_always_buy_spec(),
            market_meta={"execution_mode": "live", "confirm_live": True, "broker": "kite", "symbol": "RELIANCE", "resolved_source": "live"},
        )
        # Simulate crash after intent+fill report, before position persist: pending remains.
        meta = session.meta()
        meta["pending_order"] = {
            "tag": f"s{session.id}brecover",
            "side": "BUY",
            "quantity": 4,
            "bar_index": 20,
            "status": "filled",
            "order_id": "ORD-C",
            "settled_quantity": 0,
        }
        session.meta_json = json.dumps(meta)
        session.status = "stepping"
        session.updated_at = datetime.utcnow() - timedelta(seconds=120)
        self.db.commit()
        claimed = claim_session_for_step(self.db, session.id, self.user.id)
        self.assertIsNotNone(claimed)
        mock_recon.return_value = OrderResult(
            success=True, broker="kite", order_id="ORD-C", status="filled",
            filled_quantity=4, average_price=111.0,
        )
        out = step_paper_session(self.db, claimed, _ohlcv(20, end=_completed_end()), exhaust_completes=False, lease=claimed.step_lease)
        mock_submit.assert_not_called()
        self.assertTrue(mock_recon.called)
        self.assertEqual(int(out["position"]["shares"]), 4)
        self.assertEqual(out["status"], "active")
        self.assertIsNone(claimed.meta().get("pending_order"))

    def test_expired_step_claim_is_exclusive(self):
        import threading

        df = _ohlcv(12, end=_prior_completed())
        session = start_paper_session(
            self.db, user_id=self.user.id, df=df, spec=_always_buy_spec(),
            market_meta={"execution_mode": "live", "confirm_live": True, "broker": "kite", "symbol": "RELIANCE", "resolved_source": "live"},
        )
        session.status = "stepping"
        session.step_lease = "stale-lease"
        session.updated_at = datetime.utcnow() - timedelta(seconds=120)
        self.db.commit()
        sid = session.id
        uid = self.user.id
        barrier = threading.Barrier(2)
        claimed = [None, None]

        def _worker(idx):
            db = get_session()
            try:
                barrier.wait(timeout=5)
                claimed[idx] = claim_session_for_step(db, sid, uid)
            finally:
                db.close()

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        winners = [c for c in claimed if c is not None]
        self.assertEqual(len(winners), 1)
        self.assertNotEqual(winners[0].step_lease, "stale-lease")

    @patch("src.platform.paper.get_broker")
    @patch("src.platform.paper.reconcile_order")
    @patch("src.platform.paper.submit_and_reconcile")
    def test_lost_lease_cannot_overwrite_recovery_owner(self, mock_submit, mock_recon, mock_broker):
        from src.platform.paper import StepLeaseLost

        mock_broker.return_value = MagicMock()
        mock_recon.return_value = OrderResult(
            success=True, broker="kite", order_id="ORD-B", status="open", filled_quantity=0,
        )
        df = _ohlcv(20, end=_prior_completed())
        session = start_paper_session(
            self.db, user_id=self.user.id, df=df, spec=_always_buy_spec(),
            market_meta={"execution_mode": "live", "confirm_live": True, "broker": "kite", "symbol": "RELIANCE", "resolved_source": "live"},
        )
        sid = session.id
        uid = self.user.id
        fresh = _ohlcv(20, end=_completed_end())
        db_a = get_session()
        claimed_a = claim_session_for_step(db_a, sid, uid)
        self.assertIsNotNone(claimed_a)
        lease_a = claimed_a.step_lease
        owner_state = {}

        def _submit(**kwargs):
            if not owner_state:
                # A is blocked in broker I/O. Expire A's lease and let B recover.
                ager = get_session()
                try:
                    row = ager.query(PaperSession).filter_by(id=sid).one()
                    row.updated_at = datetime.utcnow() - timedelta(seconds=120)
                    ager.commit()
                finally:
                    ager.close()
                db_b = get_session()
                try:
                    claimed_b = claim_session_for_step(db_b, sid, uid)
                    self.assertIsNotNone(claimed_b)
                    self.assertNotEqual(claimed_b.step_lease, lease_a)
                    step_paper_session(
                        db_b,
                        claimed_b,
                        fresh,
                        exhaust_completes=False,
                        lease=claimed_b.step_lease,
                    )
                    db_b.refresh(claimed_b)
                    owner_state["status"] = claimed_b.status
                    owner_state["lease"] = claimed_b.step_lease
                    owner_state["pending"] = claimed_b.meta().get("pending_order")
                    owner_state["position"] = claimed_b.position_json
                    owner_state["cash"] = claimed_b.cash
                    owner_state["fills"] = claimed_b.fills_json
                    owner_state["meta"] = claimed_b.meta_json
                finally:
                    db_b.close()
                return OrderResult(
                    success=True, broker="kite", order_id="ORD-A", status="filled",
                    filled_quantity=4, average_price=111.0,
                )
            return OrderResult(
                success=True, broker="kite", order_id="ORD-B", status="open", filled_quantity=0,
            )

        mock_submit.side_effect = _submit
        with self.assertRaises(StepLeaseLost):
            step_paper_session(
                db_a, claimed_a, fresh, exhaust_completes=False, lease=lease_a,
            )
        db_a.close()
        check = get_session()
        try:
            row = check.query(PaperSession).filter_by(id=sid).one()
            self.assertEqual(row.status, owner_state["status"])
            self.assertNotEqual(row.status, "stopped")
            self.assertEqual(row.position_json, owner_state["position"])
            self.assertEqual(row.cash, owner_state["cash"])
            self.assertEqual(row.fills_json, owner_state["fills"])
            self.assertEqual(row.meta().get("pending_order"), owner_state["pending"])
            self.assertEqual(row.meta_json, owner_state["meta"])
            self.assertIsNotNone(owner_state["pending"])
        finally:
            check.close()

    def _takeover_during_submit(self, late_result):
        from src.platform.paper import StepLeaseLost

        df = _ohlcv(20, end=_prior_completed())
        # Leave room for the other subtest's unresolved reservation.
        strategy = _always_buy_spec()
        strategy["sizing"] = {"mode":"percent_equity","value":40}
        session = start_paper_session(
            self.db, user_id=self.user.id, df=df, spec=strategy,
            market_meta={"execution_mode": "live", "confirm_live": True, "broker": "kite", "symbol": "RELIANCE", "resolved_source": "live"},
        )
        sid = session.id
        uid = self.user.id
        fresh = _ohlcv(20, end=_completed_end())
        db_a = get_session()
        claimed_a = claim_session_for_step(db_a, sid, uid)
        self.assertIsNotNone(claimed_a)
        lease_a = claimed_a.step_lease
        owner_state = {}

        def _submit(**kwargs):
            if owner_state:
                return OrderResult(
                    success=True, broker="kite", order_id="ORD-B", status="open", filled_quantity=0,
                )
            ager = get_session()
            try:
                row = ager.query(PaperSession).filter_by(id=sid).one()
                row.updated_at = datetime.utcnow() - timedelta(seconds=120)
                ager.commit()
            finally:
                ager.close()
            db_b = get_session()
            try:
                claimed_b = claim_session_for_step(db_b, sid, uid)
                self.assertIsNotNone(claimed_b)
                step_paper_session(
                    db_b, claimed_b, fresh, exhaust_completes=False, lease=claimed_b.step_lease,
                )
                db_b.refresh(claimed_b)
                owner_state["status"] = claimed_b.status
                owner_state["pending"] = claimed_b.meta().get("pending_order")
                owner_state["position"] = claimed_b.position_json
                owner_state["cash"] = claimed_b.cash
                owner_state["fills"] = claimed_b.fills_json
                owner_state["meta"] = claimed_b.meta_json
            finally:
                db_b.close()
            if isinstance(late_result, Exception):
                raise late_result
            return late_result

        return db_a, claimed_a, lease_a, fresh, owner_state, _submit, sid

    @patch("src.platform.paper.get_broker")
    @patch("src.platform.paper.reconcile_order")
    @patch("src.platform.paper.submit_and_reconcile")
    def test_lost_lease_ignores_late_timeout_and_mismatch(self, mock_submit, mock_recon, mock_broker):
        from src.platform.paper import StepLeaseLost

        mock_broker.return_value = MagicMock()
        mock_recon.return_value = OrderResult(
            success=True, broker="kite", order_id="ORD-B", status="open", filled_quantity=0,
        )
        cases = [
            BrokerTimeoutError("late timeout"),
            OrderResult(
                success=True, broker="kite", order_id="ORD-A", status="filled",
                filled_quantity=4, average_price=111.0,
                raw={"tag": "other-intent", "side": "SELL"},
            ),
        ]
        for late in cases:
            with self.subTest(late=type(late).__name__ if isinstance(late, Exception) else "mismatch"):
                db_a, claimed_a, lease_a, fresh, owner_state, submit, sid = self._takeover_during_submit(late)
                mock_submit.side_effect = submit
                with self.assertRaises(StepLeaseLost):
                    step_paper_session(db_a, claimed_a, fresh, exhaust_completes=False, lease=lease_a)
                db_a.close()
                check = get_session()
                try:
                    row = check.query(PaperSession).filter_by(id=sid).one()
                    self.assertEqual(row.status, owner_state["status"])
                    self.assertNotEqual(row.status, "stopped")
                    self.assertEqual(row.position_json, owner_state["position"])
                    self.assertEqual(row.cash, owner_state["cash"])
                    self.assertEqual(row.fills_json, owner_state["fills"])
                    self.assertEqual(row.meta_json, owner_state["meta"])
                finally:
                    check.close()

    @patch("src.platform.paper.get_broker")
    @patch("src.platform.paper.submit_and_reconcile")
    def test_rolling_buy_sell_tags_are_unique(self, mock_submit, mock_broker):
        mock_broker.return_value = MagicMock()
        tags = []

        def _capture(**kwargs):
            tags.append(kwargs.get("tag"))
            side = kwargs.get("side")
            return OrderResult(
                success=True, broker="kite", order_id=f"ORD-{side}-{len(tags)}",
                status="filled", filled_quantity=int(kwargs.get("quantity") or 1),
                average_price=110.0,
            )

        mock_submit.side_effect = _capture
        spec = validate_spec(
            default_spec(
                name="BuyThenSell",
                indicators=[{"id": "sma_fast", "type": "sma", "params": {"period": 2}}],
                entry={"long": "close > 0"},
                exit={"long": "close > 0"},
            )
        )
        start_df = _ohlcv(20, end=_weekday_back(2))
        session = start_paper_session(
            self.db, user_id=self.user.id, df=start_df, spec=spec,
            market_meta={"execution_mode": "live", "confirm_live": True, "broker": "kite", "symbol": "RELIANCE", "resolved_source": "live"},
        )
        buy_frame = _ohlcv(20, end=_weekday_back(1))
        step_paper_session(self.db, session, buy_frame, exhaust_completes=False)
        self.db.refresh(session)
        self.assertIsNotNone(json.loads(session.position_json))
        sell_frame = _ohlcv(20, end=_completed_end())
        self.assertEqual(len(buy_frame), len(sell_frame))
        step_paper_session(self.db, session, sell_frame, exhaust_completes=False)
        self.assertEqual(len(tags), 2)
        self.assertTrue(tags[0] and tags[1])
        self.assertNotEqual(tags[0], tags[1])
        self.assertLessEqual(len(tags[0]), 20)
        self.assertLessEqual(len(tags[1]), 20)

    @patch("src.platform.paper.get_broker")
    @patch("src.platform.paper.reconcile_order")
    @patch("src.platform.paper.submit_and_reconcile")
    def test_partial_fill_uses_incremental_notional(self, mock_submit, mock_recon, mock_broker):
        mock_broker.return_value = MagicMock()
        mock_submit.return_value = OrderResult(
            success=True, broker="kite", order_id="ORD-N", status="partial",
            filled_quantity=2, average_price=100.0,
        )
        df = _ohlcv(20, end=_prior_completed())
        session = start_paper_session(
            self.db, user_id=self.user.id, df=df, spec=_always_buy_spec(),
            market_meta={"execution_mode": "live", "confirm_live": True, "broker": "kite", "symbol": "RELIANCE", "resolved_source": "live"},
            commission=0.0,
        )
        fresh = _ohlcv(20, end=_completed_end())
        step_paper_session(self.db, session, fresh, exhaust_completes=False)
        self.db.refresh(session)
        cash_after_first = session.cash
        mock_recon.return_value = OrderResult(
            success=True, broker="kite", order_id="ORD-N", status="filled",
            filled_quantity=5, average_price=120.0,
        )
        out = step_paper_session(self.db, session, fresh, exhaust_completes=False)
        self.assertEqual(int(out["position"]["shares"]), 5)
        self.assertAlmostEqual(float(out["position"]["entry_price"]), 120.0, places=6)
        # Incremental 3 shares cost 400, not 3 * latest average 120 = 360.
        self.assertAlmostEqual(cash_after_first - out["cash"], 400.0, places=6)

    def test_weekly_monday_candle_incomplete_midweek(self):
        from src.platform.paper import completed_bar_count

        now = pd.Timestamp.now(tz="Asia/Kolkata")
        this_monday = (now - pd.Timedelta(days=int(now.weekday()))).tz_localize(None).normalize()
        last_monday = this_monday - pd.Timedelta(days=7)
        forming = pd.DataFrame(
            {
                "date": [last_monday, this_monday],
                "open": [100.0, 101.0],
                "high": [101.0, 102.0],
                "low": [99.0, 100.0],
                "close": [100.5, 101.5],
                "volume": [1000, 1000],
            }
        )
        # Current week's Monday stamp is still open until Friday 15:30 IST.
        friday_close = (this_monday + pd.Timedelta(days=4)).replace(hour=15, minute=30)
        friday_close = pd.Timestamp(friday_close).tz_localize("Asia/Kolkata")
        if now <= friday_close:
            self.assertEqual(completed_bar_count(forming, "1wk"), 1)
        done = forming.iloc[[0]].copy()
        self.assertEqual(completed_bar_count(done, "1w"), 1)


class TestBrokerRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from src.api_server import app

        cls.app = app
        cls.client = app.test_client()

    def setUp(self):
        # Exercise live state transitions on an isolated DB, never a real broker.
        self.enterContext(patch("src.platform.ops.reconcile.require_account"))
        self.enterContext(patch("src.platform.paper.require_session_storage"))
        self.enterContext(patch("src.platform.routes.require_session_storage"))
        init_db()
        self.db = get_session()
        self.email = f"route-{id(self)}-{os.getpid()}@example.com"
        self.user = register_user(self.db, self.email, "password123")
        allow_fixture_orders(self.db,self.user.id)
        login = self.client.post(
            "/api/auth/login",
            json={"email": self.email, "password": "password123"},
        )
        self.token = login.get_json()["token"]
        os.environ["BROKER_LIVE_ENABLED"] = "1"
        os.environ["KITE_API_KEY"] = "key"
        os.environ["KITE_ACCESS_TOKEN"] = "token"
        os.environ["BROKER_LIVE_ALLOWED_USERS"] = str(self.user.id)

    def tearDown(self):
        self.db.close()
        os.environ.pop("BROKER_LIVE_ENABLED", None)
        os.environ.pop("BROKER_LIVE_ALLOWED_USERS", None)
        os.environ.pop("KITE_API_KEY", None)
        os.environ.pop("KITE_ACCESS_TOKEN", None)

    def _auth(self):
        return {"Authorization": f"Bearer {self.token}"}

    def test_truthy_confirm_rejected(self):
        spec = _always_buy_spec()
        resp = self.client.post(
            "/api/paper/start",
            headers=self._auth(),
            json={
                "spec": spec,
                "execution_mode": "live",
                "confirm_live": "true",
                "data_source": "live",
                "provider": "yahoo",
                "symbol": "RELIANCE",
            },
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("confirm_live", resp.get_json()["error"])

    def test_unlisted_user_cannot_start_live(self):
        os.environ["BROKER_LIVE_ALLOWED_USERS"] = "999999"
        resp = self.client.post(
            "/api/paper/start",
            headers=self._auth(),
            json={
                "spec": _always_buy_spec(),
                "execution_mode": "live",
                "confirm_live": True,
                "data_source": "live",
                "provider": "yahoo",
                "symbol": "RELIANCE",
            },
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("authorization", resp.get_json()["error"].lower())

    def test_csv_live_start_rejected(self):
        resp = self.client.post(
            "/api/paper/start",
            headers=self._auth(),
            json={
                "spec": _always_buy_spec(),
                "execution_mode": "live",
                "confirm_live": True,
                "data_source": "csv",
                "symbol": "RELIANCE",
            },
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("replay", resp.get_json()["error"].lower())

    def test_public_status_ignores_unauthenticated_probe(self):
        with patch("src.platform.broker.service.get_broker") as mock_get:
            resp = self.client.get("/api/broker/status?probe=1")
            self.assertEqual(resp.status_code, 401)
            mock_get.assert_not_called()
        passive = self.client.get("/api/broker/status")
        self.assertEqual(passive.status_code, 200)
        body = passive.get_json()
        self.assertTrue(body["success"])
        for row in body["brokers"]:
            self.assertNotIn("health", row)

    def test_concurrent_step_returns_409(self):
        spec = validate_spec(default_spec())
        start = self.client.post(
            "/api/paper/start",
            headers=self._auth(),
            json={"spec": spec, "data_source": "csv", "symbol": "RELIANCE"},
        )
        self.assertEqual(start.status_code, 200)
        sid = start.get_json()["session"]["id"]
        db = get_session()
        try:
            row = db.query(PaperSession).filter_by(id=sid).first()
            row.status = "stepping"
            row.updated_at = datetime.utcnow()
            db.commit()
        finally:
            db.close()
        resp = self.client.post(
            f"/api/paper/{sid}/step",
            headers=self._auth(),
            json={"bars": 1},
        )
        self.assertEqual(resp.status_code, 409)

    @patch("src.platform.routes.load_market_frame")
    @patch("src.platform.paper.get_broker")
    @patch("src.platform.paper.submit_and_reconcile")
    def test_rejected_stop_loss_sell_returns_stopped_session(self, mock_submit, mock_broker, mock_frame):
        mock_broker.return_value = MagicMock()
        spec = validate_spec(
            default_spec(
                name="RiskBuy",
                indicators=[{"id": "sma_fast", "type": "sma", "params": {"period": 2}}],
                entry={"long": "close > 0"},
                exit={"long": "false"},
                constraints={"allow_short": False, "stop_loss_pct": 1.0, "session": "NSE"},
            )
        )
        live_meta = {
            "resolved_source": "live",
            "symbol": "RELIANCE",
            "timeframe": "1d",
            "provider": "yahoo",
        }
        start_df = _ohlcv(20, end=_weekday_back(2))
        entry_df = _ohlcv(20, end=_weekday_back(1))
        drop_df = _ohlcv(20, end=_completed_end())
        drop_df.loc[drop_df.index[-1], "close"] = 90.0
        drop_df.loc[drop_df.index[-1], "low"] = 89.0
        mock_frame.side_effect = [
            (start_df, live_meta),
            (entry_df, live_meta),
            (drop_df, live_meta),
        ]
        mock_submit.return_value = OrderResult(
            success=True, broker="kite", order_id="ORD-BUY", status="filled",
            filled_quantity=2, average_price=109.5,
        )
        start = self.client.post(
            "/api/paper/start",
            headers=self._auth(),
            json={
                "spec": spec,
                "execution_mode": "live",
                "confirm_live": True,
                "data_source": "live",
                "provider": "yahoo",
                "symbol": "RELIANCE",
            },
        )
        self.assertEqual(start.status_code, 200, start.get_json())
        sid = start.get_json()["session"]["id"]
        entered = self.client.post(
            f"/api/paper/{sid}/step",
            headers=self._auth(),
            json={"bars": 1},
        )
        self.assertEqual(entered.status_code, 200, entered.get_json())
        self.assertIsNotNone(entered.get_json()["session"]["position"])
        shares = int(entered.get_json()["session"]["position"]["shares"])
        self.assertGreater(shares, 0)

        mock_submit.return_value = OrderResult(
            success=False, broker="kite", order_id="ORD-SL", status="rejected",
            filled_quantity=0, message="insufficient holdings",
        )
        rejected = self.client.post(
            f"/api/paper/{sid}/step",
            headers=self._auth(),
            json={"bars": 1},
        )
        body = rejected.get_json()
        self.assertEqual(rejected.status_code, 200, body)
        self.assertTrue(body["success"])
        session = body["session"]
        self.assertEqual(session["status"], "stopped")
        self.assertEqual(int(session["position"]["shares"]), shares)
        self.assertTrue(session.get("broker_errors"))
        self.assertTrue(any(f.get("action") == "BROKER_REJECT" for f in session["fills"]))
        db = get_session()
        try:
            row = db.query(PaperSession).filter_by(id=sid).one()
            self.assertEqual(row.status, "stopped")
            self.assertIsNone(row.step_lease)
            self.assertEqual(int(json.loads(row.position_json)["shares"]), shares)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
