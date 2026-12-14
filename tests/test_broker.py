"""Tests for broker paper→live order path (mocked HTTP)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp()}/broker-test.db"
os.environ.pop("BROKER_LIVE_ENABLED", None)
os.environ.pop("BROKER_EXECUTION_MODE", None)
os.environ.pop("BROKER_PROVIDER", None)
os.environ.pop("KITE_API_KEY", None)
os.environ.pop("KITE_ACCESS_TOKEN", None)
os.environ.pop("ANGEL_API_KEY", None)
os.environ.pop("ANGEL_JWT_TOKEN", None)

from src.platform.broker.base import BrokerError, OrderRequest
from src.platform.broker.factory import (
    choose_broker,
    default_execution_mode,
    live_enabled,
    require_live_allowed,
)
from src.platform.broker.service import broker_status, quantity_from_notional
from src.platform.broker.kite import KiteBrokerAdapter
from src.platform.db import init_db, get_session
from src.platform.auth import register_user
from src.platform.library import builtin_strategies
from src.platform.paper import start_paper_session, step_paper_session


def _ohlcv(n: int = 40) -> pd.DataFrame:
    dates = pd.date_range("2024-01-01", periods=n, freq="B")
    # Rising then flat so a simple MA crossover can fire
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


class TestSafetyGates(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("BROKER_LIVE_ENABLED", None)
        os.environ.pop("BROKER_EXECUTION_MODE", None)
        os.environ.pop("KITE_API_KEY", None)
        os.environ.pop("KITE_ACCESS_TOKEN", None)

    def test_paper_is_default(self):
        self.assertFalse(live_enabled())
        self.assertEqual(default_execution_mode(), "paper")

    def test_live_requires_confirm_and_env(self):
        with self.assertRaises(BrokerError):
            require_live_allowed(execution_mode="live", confirm_live=False)
        with self.assertRaises(BrokerError):
            require_live_allowed(execution_mode="live", confirm_live=True)
        os.environ["BROKER_LIVE_ENABLED"] = "1"
        with self.assertRaises(BrokerError):
            require_live_allowed(execution_mode="live", confirm_live=True)
        os.environ["KITE_API_KEY"] = "k"
        os.environ["KITE_ACCESS_TOKEN"] = "t"
        require_live_allowed(execution_mode="live", confirm_live=True)
        self.assertEqual(choose_broker(), "kite")

    def test_broker_status_hides_secrets(self):
        os.environ["KITE_API_KEY"] = "secret-key"
        os.environ["KITE_ACCESS_TOKEN"] = "secret-token"
        status = broker_status()
        blob = json.dumps(status)
        self.assertNotIn("secret-key", blob)
        self.assertNotIn("secret-token", blob)
        self.assertTrue(status["paper_is_default"])
        kite = next(b for b in status["brokers"] if b["id"] == "kite")
        self.assertTrue(kite["ready"])
        self.assertTrue(kite["credentials_present"]["KITE_API_KEY"])


class TestQuantity(unittest.TestCase):
    def test_whole_shares(self):
        # 100000 * 0.95 * (1 - 0.001) / 2500 = 37 whole shares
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
    def test_place_market_order(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b'{"status":"success","data":{"order_id":"12345"}}'
        mock_resp.json.return_value = {"status": "success", "data": {"order_id": "12345"}}
        mock_post.return_value = mock_resp

        adapter = KiteBrokerAdapter()
        result = adapter.place_order(
            OrderRequest(symbol="RELIANCE", side="BUY", quantity=1, order_type="MARKET")
        )
        self.assertTrue(result.success)
        self.assertEqual(result.order_id, "12345")
        self.assertEqual(result.broker, "kite")
        args, kwargs = mock_post.call_args
        self.assertIn("/orders/regular", args[0])
        self.assertEqual(kwargs["data"]["transaction_type"], "BUY")
        self.assertEqual(kwargs["data"]["quantity"], 1)


class TestLivePaperSession(unittest.TestCase):
    def setUp(self):
        init_db()
        self.db = get_session()
        email = f"broker-{id(self)}-{os.getpid()}@example.com"
        self.user = register_user(self.db, email, "password123")
        os.environ["BROKER_LIVE_ENABLED"] = "1"
        os.environ["KITE_API_KEY"] = "key"
        os.environ["KITE_ACCESS_TOKEN"] = "token"

    def tearDown(self):
        self.db.close()
        os.environ.pop("BROKER_LIVE_ENABLED", None)
        os.environ.pop("KITE_API_KEY", None)
        os.environ.pop("KITE_ACCESS_TOKEN", None)

    @patch("src.platform.paper.place_market_order")
    def test_live_step_places_order_on_buy(self, mock_place):
        from src.platform.broker.base import OrderResult
        from src.platform.dsl import default_spec, validate_spec

        mock_place.return_value = OrderResult(
            success=True,
            broker="kite",
            order_id="ORD-1",
            status="placed",
            message="ok",
            filled_quantity=1,
        )
        # close > sma_fast on a steadily rising series fires BUY after warmup
        spec = validate_spec(
            default_spec(
                name="AlwaysBuy",
                indicators=[{"id": "sma_fast", "type": "sma", "params": {"period": 2}}],
                entry={"long": "close > sma_fast"},
                exit={"long": "close < sma_fast"},
            )
        )
        df = _ohlcv(30)
        session = start_paper_session(
            self.db,
            user_id=self.user.id,
            df=df,
            spec=spec,
            market_meta={
                "execution_mode": "live",
                "broker": "kite",
                "symbol": "RELIANCE",
                "resolved_source": "csv",
            },
        )
        out = step_paper_session(self.db, session, df, bars=10, exhaust_completes=False)
        self.assertEqual(out["execution_mode"], "live")
        self.assertTrue(mock_place.called, "expected at least one live BUY order")
        kwargs = mock_place.call_args.kwargs
        self.assertEqual(kwargs["side"], "BUY")
        self.assertEqual(kwargs["broker"], "kite")
        self.assertGreaterEqual(kwargs["quantity"], 1)
        fills = out["fills"]
        self.assertTrue(any(f.get("broker", {}).get("order_id") == "ORD-1" for f in fills))

    def test_paper_mode_does_not_call_broker(self):
        from src.platform.dsl import default_spec, validate_spec

        with patch("src.platform.paper.place_market_order") as mock_place:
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
            mock_place.assert_not_called()


if __name__ == "__main__":
    unittest.main()
