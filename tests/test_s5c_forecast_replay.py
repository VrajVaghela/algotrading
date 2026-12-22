"""Daily forecast replay: identical decisions through batch, restart and research."""

import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/v2.db")

from causality import assert_prefix_invariant
from src.api_server import app
from src.backtest_engine import run_backtest
from src.platform.auth import create_token, register_user
from src.platform.db import get_session, init_db, PaperSession
from src.platform.dsl import validate_spec
from src.platform.dsl_strategy import DSLStrategy
from src.platform.forecast.engine import sizing_capital
from src.platform.library import get_builtin
from src.platform.nl import compile_natural_language
from src.platform.paper import start_paper_session, step_paper_session
from src.platform.research.walkforward import evaluate
from src.platform.risk import RiskConfig


def bars():
    close = np.array([99., 100., 103., 96., 97., 101., 99., 105., 112., 111., 110., 93.])
    opening = np.r_[99., close[:-1]]
    return pd.DataFrame(dict(date=pd.bdate_range("2025-01-01", periods=len(close)),
                             open=opening, close=close, high=np.maximum(opening, close)+1,
                             low=np.minimum(opening, close)-1, volume=100.))


def spec(mode="compounding", fill="next_open", **changes):
    return {**dict(universe={"symbols":["ABC"], "timeframe":"1d"},
                   forecast={"rules":[{"type":"no_rule_long"}]},
                   execution={"fill":fill, "capital_mode":mode},
                   sizing={"mode":"volatility_target","value":20, "max_leverage":1}), **changes}


def batch(frame, config, fee=.001):
    strategy = DSLStrategy(spec=config)
    return run_backtest(frame, strategy, initial_capital=1000000, commission=fee,
                        slippage=0, risk=RiskConfig.from_spec(strategy.spec, timeframe="1d"))


class ForecastReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        with get_session() as db:
            owner = register_user(db, "forecast-v2@example.com", "password123")
            cls.headers = {"Authorization":"Bearer "+create_token(owner)}
            cls.uid = owner.id
            cls.other = {"Authorization":"Bearer "+create_token(register_user(
                db, "other-v2@example.com", "password123"))}

    def test_validation_and_compiler(self):
        self.assertEqual(validate_spec(spec())["version"], 2)
        for change in (dict(version=1), dict(forecast={"rules":[{"type":"unknown"}]}),
                       dict(forecast={"rules":[{"type":"no_rule_long"}], "units":"percent"}),
                       dict(universe={"symbols":["A","A"]}), dict(execution={"rounding":"fractional"}),
                       dict(execution={"product":"MIS"}), dict(execution={"inertia":1}),
                       dict(sizing={"mode":"fixed_shares"}), dict(execution={"fill":"same_close"})):
            with self.assertRaises(ValueError, msg=change):
                validate_spec(spec(**change))
        for suffix in ("trend", "breakout_combo"):
            self.assertEqual(get_builtin("builtin_ewmac_"+suffix)["spec"]["version"], 2)
        compiled = compile_natural_language("EWMAC trend and breakout for RELIANCE")["spec"]
        self.assertEqual([r["type"] for r in compiled["forecast"]["rules"]], ["ewmac","breakout"])

    def test_frozen_target_fee_cap_filters_carry_and_sign_flip(self):
        frame = bars()
        first = batch(frame, spec(), 0)
        self.assertEqual(first.fills[0]["quantity"], 10000)
        self.assertEqual(first.fills[0]["bar_index"], 2)
        self.assertEqual(first.equity_curve.detail.iat[1]["target"], 10000)
        self.assertEqual(batch(frame, spec()).fills[0]["quantity"], 9990)
        blocked = spec(entry={"long":"close > 200"})
        self.assertFalse(batch(frame, blocked).fills)
        exits = batch(frame, spec(exit={"long":"close > 102"}))
        self.assertEqual(exits.fills[1]["action"], "SELL")
        self.assertEqual(exits.fills[1]["reason"], "filter")
        carry = {"type":"carry_equity","params":{"dividend_yield":.02,"funding":.08}}
        self.assertFalse(batch(frame, spec(forecast={"rules":[carry]})).fills)
        flip = {"type":"dsl_condition","params":{"long":"close <= 100","short":"close > 100"}}
        result = batch(frame, spec(forecast={"rules":[flip]}, constraints={"allow_short":True}))
        self.assertEqual([f["action"] for f in result.fills[:3]], ["BUY","SELL","SHORT"])
        self.assertEqual(result.fills[1]["date"], result.fills[2]["date"])

    def test_prefix_and_capital_modes(self):
        self.assertEqual(sizing_capital("loss_only", 100, 140, net_flows=30), 130)
        self.assertEqual(sizing_capital("loss_only", 100, 70, net_flows=-20), 70)
        for mode in ("compounding", "loss_only", "fixed"):
            for fill in ("next_open","next_close"):
                def history(frame):
                    result = batch(frame, spec(mode, fill))
                    output = result.equity_curve.to_dict("records")
                    for i, point in enumerate(output):
                        equity = point["equity"]
                        expected = {"compounding":equity, "fixed":1e6, "loss_only":min(1e6,equity)}
                        self.assertAlmostEqual(point["detail"]["capital"], expected[mode])
                        point["fills"] = [f for f in result.fills if f["bar_index"] == i]
                    return output
                assert_prefix_invariant(history, bars(), [1,2,3,5,10])

    def test_forecast_research_uses_same_book_and_paid_fold_liquidation(self):
        frame = bars()
        strategy = validate_spec(spec())
        result = evaluate(frame, strategy, initial_capital=1e6, slippage=0, request_timeframe="1d",
                          liquidate=False)
        self.assertEqual(result.fills, batch(frame, strategy).fills)
        fold = evaluate(frame, strategy, warmup=4, request_timeframe="1d")
        self.assertEqual(fold.fills[0]["decision_bar"], 4)
        self.assertEqual(fold.fills[-1]["reason"], "FOLD_END")
        self.assertEqual(fold.equity_curve.shares.iat[-1], 0)
        self.assertGreater(fold.fills[-1]["costs"]["commission"], 0)
        with self.assertRaisesRegex(ValueError, "daily"):
            evaluate(frame, strategy, request_timeframe="5m")

    def test_paper_restart_preserves_fit_on_rolling_window(self):
        frame = bars()
        with get_session() as db:
            with self.assertRaisesRegex(ValueError, "fixed"):
                start_paper_session(db, self.uid, frame, spec("fixed"), market_meta={"dataset_timeframe":"1d"})
            with patch("src.platform.paper.get_broker") as broker, self.assertRaisesRegex(ValueError, "v1"):
                start_paper_session(db, self.uid, frame, spec(), market_meta={"execution_mode":"live",
                                                                            "source":"live","symbol":"ABC"})
            broker.assert_not_called()
        for mode in ("compounding","loss_only"):
            config = spec(mode)
            if mode == "loss_only":
                config["forecast"] = {"rules":[{"type":"ewmac", "params":{"fast":2}}]}
                config["execution"]["fill"] = "next_close"
            config["execution"]["cost_preset"] = "india_cnc"
            result = batch(frame, config)
            with get_session() as db:
                sid = start_paper_session(db, self.uid, frame, config, initial_capital=1000000,
                                          slippage=0, market_meta={"dataset_timeframe":"1d"}).id
            for i, point in enumerate(result.equity_curve.to_dict("records")):
                with get_session() as db:
                    session = db.get(PaperSession, sid)
                    view = step_paper_session(db, session, frame.iloc[max(0,i-3):i+1], bars=1,
                                              exhaust_completes=False)
                    self.assertIn("engine_state", session.meta())
                    self.assertNotIn("engine_state", view["market_data"])
                    self.assertEqual(view["pending_intent"], point["pending_intent"])
                    self.assertEqual(view["equity_curve"][-1]["shares"], point["shares"])
                    self.assertEqual(view["equity_curve"][-1]["detail"], point["detail"])
                    self.assertAlmostEqual(view["cash"], point["cash"], places=6)
                    self.assertAlmostEqual(view["equity"], point["equity"], places=6)
            self.assertEqual(view["fills"], result.fills)

    def test_api_preview_backtest_and_owner(self):
        client = app.test_client()
        meta = dict(resolved_source="csv", dataset_timeframe="1d", symbol="ABC")
        data = {"spec":spec(), "timeframe":"1d"}
        with patch("src.platform.routes._load_frame_for_request", side_effect=lambda *a, **kw: (bars(),meta.copy())):
            preview = client.post("/api/forecast/preview", headers=self.headers, json=data)
            self.assertEqual(preview.status_code, 200, preview.text)
            backtest = client.post("/api/backtest/dsl", json=data)
            self.assertEqual(backtest.status_code, 200, backtest.text)
            self.assertEqual(preview.json["history"], backtest.json["forecast_history"])
            self.assertEqual(preview.json["history"][1]["forecast"], 10.)
            run = "/api/analytics/runs/"+str(preview.json["run_id"])
            self.assertEqual(client.get(run, headers=self.other).status_code, 404)
            self.assertEqual(client.post("/api/forecast/preview", json={"spec":spec(version=1)}).status_code, 400)
