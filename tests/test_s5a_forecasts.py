"""Causal forecast transforms and pooled as-of estimates."""

import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/forecast.db")

from causality import assert_prefix_invariant
from src.api_server import app
from src.platform.auth import create_token, register_user
from src.platform.data.panel import load_panel
from src.platform.db import init_db, get_session
from src.platform.forecast.vol import ewma_vol
from src.platform.forecast.rules import RULES, carry
from src.platform.forecast.scaling import auto_scalar, calibrate


def bars(n=320):
    close = 100 * np.cumprod(np.where(np.arange(n) % 2, 1.01, .99))
    return pd.DataFrame(dict(date=pd.bdate_range("2024-01-01", periods=n), open=close,
                             high=close+1, low=close-1, close=close, volume=1000.))


def panel(frame):
    return load_panel(["ABC"], frames={"ABC": frame}, lookback=len(frame))


EWMAC = {"type":"ewmac", "params":{"fast": 2, "slow": 8}}
BREAKOUT = {"type":"breakout", "params":{"lookback": 8}}
CARRY = {"type":"carry_equity", "params":{"dividend_yield":.015, "funding":.065}}
DSL = {"type":"dsl_condition", "params":{"indicators":[{"id":"ma","type":"sma","params":{"period":5}}],
                                         "long":"close > ma", "short":"close < ma"}}


class Rules(unittest.TestCase):
    def test_volatility_and_table(self):
        frame = bars()
        sigma = ewma_vol(frame.close)
        self.assertTrue(np.isnan(sigma.iloc[0]))
        np.testing.assert_allclose(sigma.iloc[1:], .01, atol=1e-12)
        market = panel(frame)
        for fast, value in zip([2,4,8,16,32,64], [10.6,7.5,5.3,3.75,2.65,1.87]):
            rule = {"type":"ewmac", "params":{"fast":fast, "slow":4*fast}}
            batch = calibrate(market, rule)
            self.assertEqual(batch.scalar.iat[-1], value)
            ema = lambda span: frame.close.ewm(span=span, adjust=False).mean().iat[-1]
            self.assertAlmostEqual(batch.raw.ABC.iat[-1], (ema(fast)-ema(fast*4))/(frame.close.iat[-1]*.01))
        with self.assertRaises(ValueError):
            calibrate(market, {"type":"ewmac", "params":{"fast":3,"slow":9}})
        capped = calibrate(market, {**EWMAC, "scalar": 5000})
        self.assertEqual(capped.capped.ABC.abs().max(), 20)

    def test_constant_dsl_and_zero_ranges(self):
        market = panel(bars(30))
        self.assertTrue((calibrate(market, {"type":"no_rule_long"}).capped == 10).all().all())
        self.assertEqual(set(calibrate(market, DSL).capped.ABC.dropna()), {-10.,10.})
        market.close[:] = 100.
        for rule in (BREAKOUT, EWMAC, CARRY):
            batch = calibrate(market, rule)
            self.assertTrue(batch.capped.isna().all().all())
            self.assertTrue(batch.blocked.ABC.notna().all())

    def test_weekly_asof_carry(self):
        self.assertAlmostEqual(carry(.015, .065, .25/16), -6.)
        frame = bars(20)
        frame.loc[3:, ["open","close","high","low"]] *= 1.06
        market = panel(frame)
        raw = RULES["carry_equity"]().raw(market, CARRY["params"])
        self.assertEqual(raw.ABC.iat[2], raw.ABC.iat[4])
        self.assertNotEqual(raw.ABC.iat[4], raw.ABC.iat[5])
        dated = {"dividend_yield":[{"date":"2024-01-03","value":.02},
                                    {"date":"2024-01-10","value":.08}], "funding":.05}
        x = RULES["carry_equity"]().raw(market, dated).ABC
        self.assertTrue(x.iloc[:2].isna().all())
        self.assertLess(x.iat[8], 0)
        self.assertGreater(x.iat[10], 0)
        with self.assertRaises(ValueError):
            calibrate(market, {**CARRY, "scalar":2.})

    def test_auto_pools_prior_observations_and_never_backfills(self):
        raw = pd.DataFrame({"a":[1.]*140, "b":[3.]*140})
        raw.iloc[125] = 1000.
        scalar = auto_scalar(raw)
        self.assertTrue(scalar.iloc[:125].isna().all())
        self.assertEqual(scalar.iat[125], 5.)
        self.assertLess(scalar.iat[126], 5.)
        self.assertTrue(auto_scalar(raw*0).isna().all())
        assert_prefix_invariant(auto_scalar, raw, [4, 125, 126, 130])

    def test_asof_all_rules(self):
        def history(frame):
            market = panel(frame)
            out = []
            for rule in (EWMAC, BREAKOUT, CARRY, DSL, {"type":"no_rule_long"}):
                batch = calibrate(market, rule)
                out.extend([batch.raw, batch.scalar, batch.capped, batch.blocked, batch.fit_end])
            return pd.concat(out, axis=1)
        assert_prefix_invariant(history, bars(), [2, 9, 252, 273])


class ForecastApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = app.test_client()
        cls.path = "/api/forecast/scalar-estimate"
        with get_session() as db:
            cls.auth = {"Authorization": "Bearer " + create_token(register_user(db, "scalar@example.com", "secret12"))}

    def test_visible_fit_bounds_units_and_errors(self):
        with patch("src.api_server.get_data", return_value=bars()):
            data = dict(source="csv", timeframe="1d", symbol="ABC", rules=[EWMAC, BREAKOUT, CARRY])
            response = self.client.post(self.path, json=data, headers=self.auth)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(len(response.json["rules"]), 3)
            fitted = response.json["rules"][1]
            self.assertGreaterEqual(fitted["prior_count"], 250)
            self.assertLess(fitted["fit_end"], response.json["as_of"])
            self.assertIn("units", fitted)
            self.assertIn("raw", fitted["symbols"]["ABC"])
            self.assertIn("capped", fitted["symbols"]["ABC"])
            self.assertTrue(response.json["warnings"])
            self.assertIn("run_id", response.json)
            for extra, code in [({"rules":[{"type":"bad"}]},400), ({"timeframe":"5m"},400),
                                ({"lookback":5001},413), ({"rules":[{**EWMAC,"scalar":False}]},400),
                                ({"watchlist_id":999999},404)]:
                r = self.client.post(self.path, json={**data, **extra}, headers=self.auth)
                self.assertEqual(r.status_code, code, r.text)
