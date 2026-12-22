"""Locked development windows, causal selection, owner scoping and single claims."""

from concurrent.futures import ThreadPoolExecutor
import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/wf.db")

from causality import assert_prefix_invariant
from src.api_server import app
from src.platform import limits
from src.platform.auth import create_token, register_user
from src.platform.db import init_db, get_session
from src.platform.dsl import default_spec
from src.platform.optimize import walk_forward
from src.platform.research.objectives import score
from src.platform.research.walkforward import fold_ranges, run_folds, evaluate
from src.platform.research.robustness import family_hash


def market(n=503):
    c = 100. + 7*np.sin(np.arange(n)*.3)
    return pd.DataFrame(dict(date=pd.bdate_range("2023-01-02", periods=n), open=c+.1, close=c,
                             high=c+1, low=c-1, volume=100.))


def spec():
    return default_spec(execution={"fill": "next_open"}, indicators=[{"type": "sma", "id": "avg",
                        "params": {"period": 10}}], entry={"long": "close < avg"}, exit={"long": "close > avg"})


class Folds(unittest.TestCase):
    def test_matched_cost_objectives_do_not_double_charge(self):
        result = evaluate(market(252), spec())
        metrics, net = score(result, "net_sr", penalty=17)
        self.assertEqual(net, metrics["sharpe_ratio"])
        self.assertAlmostEqual(score(result, "cost_penalized_sr", penalty=2)[1],
                               metrics["gross_sr"] - 2*metrics["annual_sr_drag"])
        self.assertAlmostEqual(metrics["return_dd"],
                               result.total_return_pct / abs(metrics["max_drawdown_pct"]))

    def test_ranges_and_legacy_overlap(self):
        self.assertEqual(fold_ranges(402, 252, 3, "rolling"), [(0, 252, 302), (50, 302, 352), (100, 352, 402)])
        self.assertEqual(fold_ranges(402, 252, 3, "anchored")[-1], (0, 352, 402))
        with self.assertRaises(limits.InsufficientData):
            fold_ranges(260, 252, 3, "rolling")
        for mode in ("rolling", "anchored"):
            out = walk_forward(market(120), spec(), n_windows=4, train_ratio=.6, mode=mode)
            self.assertEqual(len(out["windows"]), 3)
            self.assertEqual([(w["test"]["start"], w["test"]["end"]) for w in out["windows"]],
                             [(72, 88), (88, 104), (104, 120)])
        with self.assertRaises(ValueError):
            walk_forward(market(120), spec(), train_ratio=1.)

    def test_selection_sees_only_train_and_compounds_once(self):
        df = market(402)
        def run(frame):
            return run_folds(frame, spec(), folds=3, train_bars=252, param_grid={"avg.period": [5, 10]})
        base = run(df)
        for i, window in enumerate(base["windows"]):
            altered = df.copy()
            altered.loc[window["test"]["start"]:, ["open", "high", "low", "close"]] *= 3
            after = run(altered)
            self.assertEqual(window["spec_used"], after["windows"][i]["spec_used"])
            self.assertEqual(base["stitched_equity"][:i*50], after["stitched_equity"][:i*50])
        compounded = np.prod([1+w["out_of_sample"]["total_return_pct"]/100 for w in base["windows"]])
        self.assertAlmostEqual(base["stitched_equity"][-1]["equity"], 100000 * compounded)
        self.assertEqual(len(base["stitched_equity"]), 150)

    def test_warmup_is_flat_and_final_exit_charges_cost(self):
        df = market(300)
        strategy = {**spec(), "entry": {"long": "avg > 0"}, "exit": {"long": "false"}}
        result = evaluate(df, strategy, warmup=252)
        self.assertEqual(result.fills[0]["bar_index"], 253)
        self.assertEqual(result.fills[-1]["reason"], "FOLD_END")
        self.assertGreater(sum(result.fills[-1]["costs"].values()), 0)
        self.assertIsNone(result.position)
        self.assertEqual(result.equity_curve.equity.iat[-1], result.final_value)
        def history(frame):
            return evaluate(frame, strategy, warmup=0, liquidate=False).equity_curve
        assert_prefix_invariant(history, df.iloc[:48], [8, 10, 12, 30])


class ResearchAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = app.test_client()
        with get_session() as db:
            cls.owner, cls.other, cls.third = [
                {"Authorization": "Bearer " + create_token(register_user(db, email, "secret12"))}
                for email in ("wf-owner@example.com", "wf-other@example.com", "wf-third@example.com")]
        cls.path = "/api/research/walk-forward-v2"
        cls.claim = "/api/research/holdout-test"
        cls.trials = "/api/research/trials"
        cls.payload = {"source": "csv", "spec": spec(), "param_grid": {"avg.period": [5, 10, -1]},
                       "train_bars": 252, "folds": 3}

    def test_lock_trials_and_atomic_claim(self):
        with patch("src.api_server.get_data", return_value=market()):
            result = self.client.post(self.path, json=self.payload, headers=self.owner)
            self.assertEqual(result.status_code, 200, result.text)
            data = result.json
            self.assertEqual(data["holdout"]["cutoff"], 402)
            self.assertEqual(data["trial_count"], 9)
            self.assertEqual(len(data["stitched_equity"]), 150)
            self.assertEqual(self.client.get(self.trials).status_code, 401)
            self.assertFalse(self.client.get(self.trials, headers=self.other).json["trials"])
            logged = self.client.get(self.trials, headers=self.owner).json["trials"]
            self.assertEqual(sum(bool(t["error"]) for t in logged), 3)
            renamed = spec()
            renamed["name"] = "try again"
            renamed["indicators"][0]["params"]["period"] = 20
            self.assertEqual(family_hash(renamed), family_hash(spec()))
            rerun = self.client.post(self.path, json={**self.payload, "spec": renamed}, headers=self.owner)
            self.assertEqual(rerun.json["holdout"]["id"], data["holdout"]["id"])
            self.assertEqual(rerun.json["holdout"]["chosen_spec_hash"], data["holdout"]["chosen_spec_hash"])
            preview = self.client.post("/api/backtest/dsl", headers=self.owner, json={"spec": renamed, "source":"csv"})
            self.assertEqual(len(preview.json["equity_curve"]), 402)
            self.assertEqual(preview.json["research"]["trial_count"], 19)
            cropped = self.client.post("/api/backtest/dsl", headers=self.owner,
                                       json={"spec": renamed, "source": "csv", "lookback": 400})
            self.assertEqual(len(cropped.json["equity_curve"]), 299)
            legacy = self.client.post("/api/research/walk-forward", headers=self.owner,
                                      json={"spec": renamed, "n_windows": 2})
            self.assertEqual(legacy.json["windows"][-1]["test"]["end"], 402)
            self.assertTrue(legacy.json["warnings"])
        body = {"holdout_id": data["holdout"]["id"]}
        self.assertEqual(self.client.post(self.claim, json=body).status_code, 401)
        self.assertEqual(self.client.post(self.claim, headers=self.other, json=body).status_code, 404)
        self.assertEqual(self.client.post(self.claim, headers=self.owner, json={**body, "spec": spec()}).status_code, 400)
        def claim(_):
            with app.test_client() as client:
                return client.post(self.claim, headers=self.owner, json=body)
        with ThreadPoolExecutor(2) as pool:
            attempts = list(pool.map(claim, range(2)))
        self.assertEqual(sorted(r.status_code for r in attempts), [200, 409])
        success = next(r.json for r in attempts if r.status_code == 200)
        self.assertEqual(success["bars"], 101)
        self.assertEqual(claim(0).status_code, 409)
        repeat = self.client.post(self.claim, headers=self.owner,
                                  json={**body, "rerun": True, "reason": "reproduce results"})
        self.assertEqual(repeat.json["state"], "contaminated")
        self.assertEqual(claim(0).status_code, 409)

    def test_anonymous_and_holdout_perturbation(self):
        df = market()
        with patch("src.api_server.get_data", return_value=df):
            anonymous = self.client.post(self.path, json=self.payload).json
            self.assertIsNone(anonymous["holdout"])
            original = self.client.post(self.path, json=self.payload, headers=self.third).json
        altered = df.copy()
        altered.loc[402:, ["open", "high", "low", "close"]] *= 4
        with patch("src.api_server.get_data", return_value=altered):
            changed = self.client.post(self.path, json=self.payload, headers=self.third).json
        self.assertEqual(original["windows"], changed["windows"])
        self.assertEqual(original["stitched_equity"], changed["stitched_equity"])

    def test_failed_grid_is_audited_and_prior_preview_not_blind(self):
        with get_session() as db:
            auth = {"Authorization": "Bearer " + create_token(register_user(db, "wf-seen@example.com", "secret12"))}
        with patch("src.api_server.get_data", return_value=market()):
            self.assertEqual(self.client.post("/api/backtest/dsl", json=self.payload, headers=auth).status_code, 200)
            for extra, code in [({"folds": 13}, 413), ({"train_bars": 251}, 422),
                                ({"param_grid": {"avg.fake": [2]}}, 400),
                                ({"param_grid": {"avg.period": [-1, -2]}}, 422)]:
                response = self.client.post(self.path, json={**self.payload, **extra}, headers=auth)
                self.assertEqual(response.status_code, code, response.text)
            rows = self.client.get(self.trials, headers=auth).json["trials"]
            self.assertEqual(sum(bool(r["error"]) for r in rows), 2)
            data = self.client.post(self.path, json=self.payload, headers=auth).json
            self.assertEqual(data["holdout"]["state"], "contaminated")
            body = {"holdout_id": data["holdout"]["id"]}
            self.assertEqual(self.client.post(self.claim, headers=auth, json=body).status_code, 409)
            self.assertEqual(self.client.post(self.claim, headers=auth, json={**body, "rerun": True}).status_code, 400)

    def test_signed_in_tearsheet_before_lock_hides_holdout(self):
        with get_session() as db:
            auth = {"Authorization": "Bearer " + create_token(register_user(db, "wf-sheet@example.com", "secret12"))}
        with patch("src.api_server.get_data", return_value=market()):
            sheet = self.client.post("/api/analytics/tearsheet", headers=auth,
                                     json={"source": "csv", "spec": spec()})
            self.assertEqual(sheet.status_code, 200, sheet.text)
            daily = sheet.json["tearsheet"]["daily"]
            self.assertEqual(len(daily), 402)
            self.assertLess(str(daily[-1]["date"])[:10], "2024-07-17")
            locked = self.client.post(self.path, json=self.payload, headers=auth)
            self.assertEqual(locked.status_code, 200, locked.text)
            self.assertEqual(locked.json["holdout"]["state"], "locked")
            claim = self.client.post(self.claim, headers=auth,
                                     json={"holdout_id": locked.json["holdout"]["id"]})
            self.assertEqual(claim.status_code, 200, claim.text)

    def test_sizing_preview_after_lock_uses_development_close(self):
        frame = market()
        with get_session() as db:
            auth = {"Authorization": "Bearer " + create_token(register_user(db, "wf-size@example.com", "secret12"))}
        with patch("src.api_server.get_data", return_value=frame):
            locked = self.client.post(self.path, json=self.payload, headers=auth)
            self.assertEqual(locked.status_code, 200, locked.text)
            preview = self.client.post("/api/research/sizing-preview", headers=auth,
                                       json={"source": "csv", "spec": spec(), "mode": "percent_equity"})
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertEqual(preview.json["market_data"]["bars"], 402)
            self.assertAlmostEqual(preview.json["sizing"]["price"], float(frame.close.iat[401]))
            self.assertNotAlmostEqual(preview.json["sizing"]["price"], float(frame.close.iat[-1]))
            bare = self.client.post("/api/research/sizing-preview", headers=auth,
                                    json={"source": "csv", "mode": "percent_equity"})
            self.assertEqual(bare.status_code, 200, bare.text)
            self.assertEqual(bare.json["market_data"]["bars"], 402)
            self.assertAlmostEqual(bare.json["sizing"]["price"], float(frame.close.iat[401]))
            self.assertNotAlmostEqual(bare.json["sizing"]["price"], float(frame.close.iat[-1]))

    def test_fold_end_skips_quarantined_last_bar(self):
        df = market(300)
        df["tradable"] = True
        df.loc[df.index[-1], "tradable"] = False
        strategy = {**spec(), "entry": {"long": "avg > 0"}, "exit": {"long": "false"}}
        result = evaluate(df, strategy, warmup=252)
        fold_exits = [fill for fill in result.fills if fill.get("reason") == "FOLD_END"]
        self.assertTrue(fold_exits)
        self.assertNotEqual(fold_exits[-1]["bar_index"], 299)
        self.assertTrue(bool(df.tradable.iat[fold_exits[-1]["bar_index"]]))
        self.assertIsNone(result.position)
