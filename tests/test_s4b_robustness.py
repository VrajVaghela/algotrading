"""Deterministic null tests, local parameter stability and as-of selection."""

import math
import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/robust.db")

from causality import assert_prefix_invariant
from src.api_server import app
from src.platform.auth import create_token, register_user
from src.platform.db import get_session, init_db
from src.platform.dsl import default_spec
from src.platform.research import significance as sig
from src.platform.research.robustness import neighborhood, sensitivity_grid
from src.platform.research.walkforward import evaluate


def bars(n=120):
    c = 100. + np.sin(np.arange(n)*.55) * 3
    return pd.DataFrame(dict(date=pd.bdate_range("2024-01-01", periods=n), close=c, open=c+.1,
                             high=c+1, low=c-1, volume=np.arange(n)+100.))


SPEC = default_spec(version=2, indicators=[{"id": "avg", "type": "sma", "params": {"period": 4}}],
                    entry={"long": "close < avg"}, exit={"long": "close > avg"})
GRID = {"avg.period": [3, 5, 7]}


class Significance(unittest.TestCase):
    def test_gaussian_daily_units_and_shrinkage(self):
        for z, p in [(1.282,.1), (1.645,.05), (2.326,.01), (3.091,.001)]:
            self.assertAlmostEqual(sig.one_sided(z), p, places=3)
        x = np.arange(1000)-499.5
        result = sig.gaussian_test(x / x.std(ddof=1) + .1)
        self.assertAlmostEqual(result["z"], math.sqrt(10))
        self.assertAlmostEqual(result["years"], 4 / 2.52)
        self.assertIsNone(sig.gaussian_test([0., 0.])["p"])
        self.assertIsNone(sig.gaussian_test([-1., 0.])["years"])
        self.assertEqual(list(sig.SHRINKAGE.values()), [.25, .75, .60, .75, .70, .65])

    def test_seeded_price_resampling_and_null_denominator(self):
        df = bars(8)
        path = sig.relative_path(df, np.random.default_rng(4))
        self.assertTrue((path.low <= path[["close","open"]].min(axis=1)).all())
        self.assertTrue((path.high >= path[["close","open"]].max(axis=1)).all())
        source = df.iloc[1:].reset_index(drop=True)
        for i in range(1, len(df)):
            j = int(path.volume.iat[i] - 101)
            for key in ("open", "high", "low", "close"):
                self.assertAlmostEqual(path[key].iat[i]/path.close.iat[i-1], source[key].iat[j]/df.close.iat[j])
        self.assertEqual(sig.null_summary(2., [0., 2., 3., None]),
                         {"p": .75, "valid": 3, "failed": 1, "exceedances": 2})
        self.assertIsNone(sig.null_summary(2., [None])["p"])

    def test_blocks_and_randomized_timeline(self):
        sample = sig.block_sample(np.arange(11), 4, np.random.default_rng(123))
        self.assertEqual(len(sample), 11)
        for start in range(0, 11, 4):
            self.assertTrue((np.diff(sample[start:start+4]) == 1).all())
        x = np.sin(np.arange(40))
        self.assertEqual(sig.bootstrap_sharpe_ci(x, 3, 8, 7), sig.bootstrap_sharpe_ci(x, 3, 8, 7))
        observed = evaluate(bars(), SPEC)
        randomized = sig.randomized_replay(bars(), SPEC, observed, np.random.default_rng(2))
        def exposures(result):
            return [(t.side, b["bar_index"]-a["bar_index"])
                    for t, a, b in zip(result.trades, result.fills[::2], result.fills[1::2])]
        self.assertEqual(exposures(observed), exposures(randomized))
        self.assertNotEqual(observed.trades[0].entry_date, randomized.trades[0].entry_date)
        self.assertTrue(all(sum(f["costs"].values()) > 0 for f in randomized.fills))

    def test_aggregate_work_rejected_before_replay(self):
        from src.platform import limits
        with patch.object(sig, "evaluate") as replay, self.assertRaises(limits.LimitExceeded):
            sig.significance(bars(500), SPEC, nulls=["prices", "entries", "bootstrap"], draws=500)
        replay.assert_not_called()


class Sensitivity(unittest.TestCase):
    def test_neighborhood_edges_ties_negative_and_missing(self):
        self.assertEqual(neighborhood([[1.,1.,1.]], "smooth")["selected"], [0,0])
        self.assertEqual(neighborhood([[1.,1.,1.]], "best")["label"], "stable")
        spike = neighborhood([[.1, 5., .1, 3., 3., 3.]], "smooth")
        self.assertEqual(spike["label"], "spike")
        self.assertEqual(spike["selected"], [0,4])
        self.assertAlmostEqual(neighborhood([[1., .8], [.9, None]], "best")["plateau"], .85)
        for matrix in ([[1.]], [[0., -1.]], [[-1., -2.]], [[None, 1.]]):
            self.assertIsNone(neighborhood(matrix, "best")["plateau"])

    def test_selection_and_forecast_ignore_future_labels(self):
        def history(frame):
            result = sensitivity_grid(frame, SPEC, GRID, train_bars=50, selection="smooth", ensemble=True)
            return [None]*50 + [(result["members"], p["forecast"]) for p in result["forecast"]]
        assert_prefix_invariant(history, bars(), [60, 85])
        result = sensitivity_grid(bars(), SPEC, GRID, train_bars=50, selection="smooth", ensemble=True)
        self.assertGreater(len(result["members"]), 1)
        self.assertEqual(len(result["forecast"]), 70)
        self.assertTrue(all(abs(p["forecast"]) <= 1 for p in result["forecast"]))

    def test_two_axes_and_equal_weight_forecasts(self):
        strategy = {**SPEC, "indicators": [*SPEC["indicators"], {"id": "slow", "type": "ema"}],
                    "entry": {"long": "close < avg and close < slow"}}
        grid = {"avg.period": [3,5], "slow.period": [6,8,10]}
        result = sensitivity_grid(bars(), strategy, grid, train_bars=60, ensemble=True)
        self.assertEqual(np.shape(result["matrix"]), (2,3))
        forecasts = []
        for params in result["members"]:
            single = sensitivity_grid(bars(), strategy, {k:[v] for k,v in params.items()}, train_bars=60)
            forecasts.append([p["forecast"] for p in single["forecast"]])
        np.testing.assert_allclose(np.mean(forecasts, axis=0), [r["forecast"] for r in result["forecast"]])


class ResearchAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = app.test_client()
        with get_session() as db:
            cls.auth = {"Authorization": "Bearer " + create_token(register_user(db, "s4b@example.com", "secret12"))}
            cls.other = {"Authorization": "Bearer " + create_token(register_user(db, "s4b2@example.com", "secret12"))}
        cls.body = dict(source="csv", spec=SPEC, draws=5, seed=43, block_length=3)

    def post(self, endpoint, **options):
        with patch("src.api_server.get_data", return_value=bars()):
            return self.client.post("/api/research/"+endpoint, headers=self.auth, json={**self.body, **options})

    def test_api_locked_repeatability_and_private_reports(self):
        args = {"nulls": ["prices", "entries", "bootstrap"]}
        a, b = [self.post("significance", **args) for _ in range(2)]
        self.assertEqual(a.status_code, 200, a.text)
        self.assertEqual(a.json["gaussian"]["n"], 96)
        self.assertEqual(a.json["simulations"], b.json["simulations"])
        for test in a.json["simulations"].values():
            self.assertEqual(test["valid"] + test["failed"], 5)
        grid = self.post("sensitivity", param_grid=GRID, train_bars=60, ensemble=True)
        self.assertEqual(grid.status_code, 200, grid.text)
        self.assertEqual(len(grid.json["forecast"]), 36)
        self.assertEqual(grid.json["holdout"]["id"], a.json["holdout"]["id"])
        self.assertEqual(grid.json["trial_count"], b.json["trial_count"] + 3)
        path = "/api/analytics/runs/" + str(grid.json["run_id"])
        self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.get(path, headers=self.other).status_code, 404)
        self.assertEqual(self.client.get(path, headers=self.auth).status_code, 200)

    def test_validation_and_work_caps(self):
        for options, status in [({"draws": 501}, 413), ({"seed": True}, 400),
                                ({"nulls": ["unknown"]}, 400), ({"block_length": 100}, 400),
                                ({"nulls": ["entries"], "spec": {**SPEC, "constraints": {"stop_loss_pct": 2}}}, 400)]:
            self.assertEqual(self.post("significance", **options).status_code, status)
        self.assertEqual(self.post("sensitivity", param_grid={"avg.period": list(range(51))}).status_code, 413)
        self.assertEqual(self.post("sensitivity", param_grid=GRID, train_bars=110).status_code, 422)
