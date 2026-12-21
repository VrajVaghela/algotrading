"""Platform Phase 1 tests: DSL, NL, auth, paper."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import os
os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp()}/test.db"
os.environ["JWT_SECRET"] = "unit-test-jwt-secret-not-for-production"

from src.platform.db import init_db, get_session, User, StrategyRecord
from src.platform.dsl import validate_spec, DSLValidationError, default_spec
from src.platform.nl import compile_natural_language
from src.platform.dsl_strategy import DSLStrategy
from src.platform.library import builtin_strategies
from src.platform.auth import register_user, authenticate, create_token, decode_token
from src.platform.paper import start_paper_session, step_paper_session
from src.data_loader import load_sample_data
from src.backtest_engine import run_backtest


class TestDSL(unittest.TestCase):
    def test_validate_default(self):
        spec = validate_spec(default_spec())
        self.assertEqual(spec["indicators"][0]["type"], "rsi")

    def test_reject_unknown_indicator(self):
        with self.assertRaises(DSLValidationError):
            validate_spec({
                "indicators": [{"id": "x", "type": "hack"}],
                "entry": {"long": "x > 1"},
                "exit": {"long": "x < 1"},
            })

    def test_reject_function_calls(self):
        with self.assertRaises(DSLValidationError):
            validate_spec({
                "indicators": [{"id": "rsi", "type": "rsi", "params": {"period": 14}}],
                "entry": {"long": "open('x')"},
                "exit": {"long": "rsi > 70"},
            })


class TestNL(unittest.TestCase):
    def test_rsi_vwap_compile(self):
        result = compile_natural_language(
            "Buy when RSI is below 30 and price above VWAP. Exit when RSI above 65.",
            use_llm=False,
        )
        spec = result["spec"]
        ids = {i["id"] for i in spec["indicators"]}
        self.assertIn("rsi", ids)
        self.assertIn("vwap", ids)
        self.assertIn("rsi", spec["entry"]["long"])


class TestDSLStrategy(unittest.TestCase):
    def test_signals_and_backtest(self):
        df = load_sample_data()
        for item in builtin_strategies()[:3]:
            strategy = DSLStrategy(spec=item["spec"])
            result = run_backtest(df, strategy, initial_capital=100000)
            self.assertGreater(len(result.equity_curve), 0)
            self.assertEqual(result.strategy_name, item["spec"]["name"])


class TestPathsAndEntrypoint(unittest.TestCase):
    def test_normalize_postgres_url(self):
        from src.platform.paths import normalize_database_url

        self.assertEqual(
            normalize_database_url("postgres://u:p@h/db"),
            "postgresql+psycopg2://u:p@h/db",
        )
        self.assertEqual(
            normalize_database_url("postgresql://u:p@h/db"),
            "postgresql+psycopg2://u:p@h/db",
        )

    def test_uploads_outside_project_tree(self):
        from src.platform.paths import project_root, writable_uploads_dir

        uploads = writable_uploads_dir().resolve()
        root = project_root().resolve()
        self.assertFalse(str(uploads).startswith(str(root) + os.sep) or uploads == root)

    def test_flask_entrypoint(self):
        import app as app_module
        import main
        from app import app as root_app
        from src.api_server import app as flask_app

        self.assertIs(root_app, flask_app)
        self.assertIs(app_module.app, flask_app)
        self.assertIs(main.app, flask_app)
        self.assertTrue(hasattr(flask_app, "route"))
        rules = {str(r) for r in flask_app.url_map.iter_rules()}
        self.assertTrue(any("/api/auth/register" in r for r in rules))


class TestAuthAndPaper(unittest.TestCase):
    def setUp(self):
        init_db()
        self.db = get_session()

    def tearDown(self):
        self.db.close()

    def test_register_login_token(self):
        user = register_user(self.db, "trader@example.com", "secret12", "Trader")
        token = create_token(user)
        payload = decode_token(token)
        self.assertEqual(payload["email"], "trader@example.com")
        self.assertEqual(payload["sub"], str(user.id))
        self.assertIsInstance(payload["sub"], str)
        again = authenticate(self.db, "trader@example.com", "secret12")
        self.assertEqual(again.id, user.id)

    def test_paper_step(self):
        user = register_user(self.db, "paper@example.com", "secret12")
        df = load_sample_data()
        spec = builtin_strategies()[0]["spec"]
        session = start_paper_session(self.db, user.id, df, spec, initial_capital=50000)
        out = step_paper_session(self.db, session, df, bars=5)
        self.assertEqual(out["bar_index"], 5)
        self.assertIn(out["status"], ("active", "completed"))


if __name__ == "__main__":
    unittest.main()
