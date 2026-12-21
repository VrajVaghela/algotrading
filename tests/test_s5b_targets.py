"""Table lookups, paired fit clock and single-instrument target arithmetic."""

from itertools import permutations
import os
import tempfile
import unittest

import numpy as np
import pandas as pd

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/targets.db")

from causality import assert_prefix_invariant
from src.api_server import app
from src.platform.auth import create_token, register_user
from src.platform.data.panel import load_panel
from src.platform.db import get_session, init_db
from src.platform.forecast.combine import combine, diversification_multiplier
from src.platform.forecast.engine import target_position, trade_delta, round_block
from src.platform.forecast.handcraft import handcraft, sr_factor


def corr(a, b, c):
    return np.array([[1,a,b],[a,1,c],[b,c,1.]])


class Weights(unittest.TestCase):
    def test_handcraft_rows_and_permutations(self):
        for rho, weights in [
            ((0,.5,0), [30,40,30]), ((0,.9,0), [27,46,27]), ((.5,0,.5), [37,26,37]),
            ((0,.5,.9), [45,45,10]), ((.9,0,.9), [39,22,39]), ((.5,.9,.5), [29,42,29]),
            ((.9,.5,.9), [42,16,42]),
        ]:
            for indices in permutations(range(3)):
                matrix = corr(*rho)[np.ix_(indices,indices)]
                report = handcraft(matrix)
                np.testing.assert_allclose(report["weights"], np.array(weights)[list(indices)]/100)
        np.testing.assert_allclose(handcraft(corr(-.1,-.2,.82))["weights"], [.46,.27,.27])

    def test_table_12_and_groups(self):
        self.assertEqual([sr_factor(.25, mode) for mode in "ABC"], [1.48,1.15,1.])
        self.assertAlmostEqual(sr_factor(.225, "A"), 1.425)
        self.assertEqual(sr_factor(-3, "A"), .32)
        self.assertEqual(sr_factor(1., "B"), 1.35)
        adjusted = handcraft(np.eye(2), sharpes=[.5, 0.], years=11)
        np.testing.assert_allclose(adjusted["weights"], [.575, .425])
        np.testing.assert_allclose(handcraft(np.eye(2), sharpes=[.5,0.], years=10)["weights"], [.5,.5])
        matrix = np.eye(4)
        matrix[0,1] = matrix[1,0] = .97
        report = handcraft(matrix)
        self.assertTrue(report["warnings"])
        np.testing.assert_allclose(report["weights"], [1/6,1/6,1/3,1/3])
        np.testing.assert_allclose(handcraft(np.eye(5))["weights"], [.2]*5)

    def test_diversification_uses_unrounded_matrix(self):
        for rho, expected in [(.5,1.15470054),(-.4,1.41421356),(.4,1/np.sqrt(.7))]:
            self.assertAlmostEqual(diversification_multiplier([.5,.5], [[1,rho],[rho,1]]), expected)
        self.assertEqual(diversification_multiplier([.1]*10, np.eye(10)), 2.5)


def bars(n=90):
    c = 100 + np.sin(np.arange(n)/4)*3
    return pd.DataFrame(dict(date=pd.bdate_range("2025-01-01", periods=n), open=c, close=c, high=c+1,
                             low=c-1, volume=100.))


def panel(df):
    return load_panel(["ABC"], frames={"ABC":df}, lookback=len(df))


class Targets(unittest.TestCase):
    def test_prior_correlation_excludes_current_close_and_missing_rules(self):
        rules = [{"type":"ewmac", "params":{"fast":i}, "scalar":1.} for i in (2,4)]
        market = panel(bars())
        result = combine(market, {"rules":rules})
        values = pd.concat([b.capped.ABC for b in result.rules.values()], axis=1)
        self.assertAlmostEqual(result.fits[-1]["correlations"][0][1], values.iloc[:-1].corr().iat[0,1])
        self.assertIsNone(result.fits[10]["correlations"])
        self.assertTrue(result.fits[10]["warnings"])
        self.assertEqual(result.fdm.iat[10], 1.)
        blocked = {"type":"ewmac", "scalar":"auto", "weight":.5}
        constant = {"type":"no_rule_long", "weight":.5}
        cfg = {"rules":[blocked, constant], "weights_method":"explicit"}
        self.assertTrue(combine(market, cfg).combined.ABC.isna().all())
        blocked["weight"], constant["weight"] = 0., 1.
        self.assertTrue(combine(market, cfg).combined.ABC.eq(10).all())

    def test_rounding_inertia_and_leverage(self):
        self.assertEqual([round_block(x) for x in (2.5,-2.5,.49)], [3,-3,0])
        self.assertEqual([trade_delta(1000, pos) for pos in (950,900,880)], [0,0,120])
        self.assertEqual(trade_delta(0, -10), 10)
        self.assertEqual(trade_delta(-2, 2), -4)
        args = dict(capital=1000000., annual_target=.2, price=100., sigma=.01, forecast=10.)
        target = target_position(**args)
        self.assertEqual(target["subsystem"], 12500.)
        self.assertEqual(target["target"], 10000)
        self.assertEqual(target_position(**args, position=9000)["delta"], 0)
        self.assertEqual(target_position(**args, position=9000, force_flat=True)["delta"], -9000)
        self.assertEqual(target_position(**{**args, "forecast": -10})["target"], 0)
        self.assertEqual(target_position(**{**args, "sigma": 0}, position=80)["delta"], 0)
        self.assertEqual(target_position(**{**args, "sigma": 0}, force_flat=True, position=80)["delta"], -80)

    def test_combined_forecasts_and_targets_are_prior_only(self):
        rules = [{"id":f"e{i}", "type":"ewmac", "params":{"fast":i}} for i in (2,4,8)]
        def history(frame):
            market = panel(frame)
            series = combine(market, {"rules":rules, "weights_method":"handcrafted"})
            return [dict(weights=series.weights.iloc[i].tolist(), fdm=series.fdm.iat[i],
                         forecast=f, delta=target_position(capital=100000., price=p, sigma=.01,
                         forecast=f, annual_target=.2)["delta"])
                    for i, (p, f) in enumerate(zip(market.close.ABC, series.combined.ABC))]
        assert_prefix_invariant(history, bars(), [12, 33, 64, 82])
        market = panel(bars())
        single = combine(market, {"rules":[{"type":"no_rule_long"}]})
        self.assertTrue(single.fdm.eq(1).all())
        combined = combine(market, {"rules":[{"type":"no_rule_long", "weight":1.}],
                                    "weights_method":"explicit", "fdm":2.5})
        self.assertTrue(combined.combined.ABC.eq(20).all())
        with self.assertRaises(ValueError):
            combine(market, {"rules":rules, "weights_method":"explicit"})


class HandcraftAPI(unittest.TestCase):
    def test_permissions_explanations_and_bad_inputs(self):
        init_db()
        client = app.test_client()
        with get_session() as db:
            owner, other = [{"Authorization":"Bearer "+create_token(register_user(db, name, "secret12"))}
                            for name in ("hc@example.com", "hc-other@example.com")]
        path = "/api/forecast/handcraft"
        response = client.post(path, headers=owner, json={"correlations":corr(0,.5,.9).tolist()})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json["weights"], [.45,.45,.1])
        self.assertTrue(response.json["detail"])
        run = "/api/analytics/runs/" + str(response.json["run_id"])
        self.assertEqual(client.get(run, headers=other).status_code, 404)
        scenario = {"correlations":[[1]], "forecasts":[10],
                    "account":dict(capital=1000000, annual_target=.2, price=100, sigma=.01, cash=950.)}
        preview = client.post(path, json=scenario).json
        self.assertEqual(preview["target"]["delta"], 9)
        self.assertEqual(preview["combined"], 10)
        for invalid in ({"groups":[[0],[0]]}, {"forecasts":[1,2]}, {"account":{}}, {"years":-1}):
            self.assertEqual(client.post(path, json={**scenario, **invalid}).status_code, 400)
        for matrix in ([], [[1,.3],[.2,1]], [[0]], [[1,2],[2,1]], [[1,"x"],["x",1]]):
            self.assertEqual(client.post(path, json={"correlations":matrix}).status_code, 400)
