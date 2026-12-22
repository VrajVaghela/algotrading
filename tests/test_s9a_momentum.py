"""Momentum labels stop at the training boundary; positions use trailing observations only."""

import math
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from causality import assert_prefix_invariant
from test_s5c_forecast_replay import batch
from test_s6a_portfolio_weights import market, returns

from src.api_server import app
from src.platform.auth import create_token, register_user
from src.platform.db import PaperSession, get_session, init_db
from src.platform.dsl import validate_spec
from src.platform.library import get_builtin
from src.platform.nl import compile_natural_language
from src.platform.paper import start_paper_session, step_paper_session
from src.platform.portfolio.runner import PortfolioSpec, run_portfolio
from src.platform.research.momentum_scan import pair_indices, regime, scan
from src.platform.strategies.momentum import ranked_weights, time_series, tranches


def basket(short=False, skip=21):
    spec = get_builtin("builtin_xs_momentum")["spec"]
    spec["universe"]["symbols"] = list("ABC")
    spec["constraints"]["allow_short"] = short
    spec["execution"].pop("product")
    spec["forecast"]["rules"][0]["params"]["skip"] = skip
    return validate_spec(spec)


class Diagnostics(unittest.TestCase):
    def test_unequal_horizons_and_fisher(self):
        self.assertEqual(pair_indices(17, 5, 1, False).tolist(), [5, 10, 15])
        self.assertEqual(pair_indices(17, 1, 5, True).tolist(), [1, 7])
        prices = pd.Series([10.0, 11, 9, 12, 13, 15, 14, 12])
        cells = scan(prices)["cells"]
        r = np.corrcoef(prices.pct_change().iloc[1:-1], prices.pct_change().iloc[2:])[
            0, 1
        ]
        self.assertEqual(cells[0]["n"], 6)
        self.assertAlmostEqual(cells[0]["r"], r)
        self.assertAlmostEqual(
            cells[0]["p"], math.erfc(abs(math.atanh(r)) * math.sqrt(1.5))
        )
        self.assertIsNone(cells[1]["p"])
        self.assertIsNone(scan(prices * 0 + 1)["cells"][0]["r"])
        for strict in (True, False):
            for cell in scan(pd.Series(range(1, 2001)), strict)["cells"]:
                lag, h = cell["lookback"], cell["hold"]
                stride = lag + h if strict else max(lag, h)
                self.assertEqual(cell["n"], 1 + (1999 - lag - h) // stride)

    def test_maturity_and_regime_prefix(self):
        price = (1 + returns(440).A).cumprod()

        def choices(close):
            return [
                scan(close.iloc[:n])["selected"] if n in (17, 30, 45) else None
                for n in range(1, len(close) + 1)
            ]

        assert_prefix_invariant(choices, price[:50], [17, 31, 45])
        assert_prefix_invariant(
            lambda p: regime(p)["history"], price, [125, 276, 401, 430]
        )
        last = regime(price)["history"][-1]
        self.assertAlmostEqual(
            last["vol_proxy"], price.pct_change().iloc[-126:].std() * math.sqrt(252)
        )
        self.assertTrue(math.isfinite(last["momentum_sr"]))

    def test_rank_tie_skip_cohort_expiry(self):
        self.assertEqual(
            ranked_weights({"C": 1, "A": 1, "B": 1}, 1, True), {"A": 0.5, "C": -0.5}
        )
        scores = pd.DataFrame({"A": [2] + [0] * 25, "B": [1] * 26})
        rows = tranches(scores, scores.notna(), 1, False)
        self.assertEqual(rows[0], {"A": 0.04})
        self.assertAlmostEqual(rows[24]["B"], 0.96)
        self.assertNotIn("A", rows[25])
        self.assertEqual(time_series(pd.Series([1, 2, 0, 0]), 1, 2).iloc[-1], -5)
        data = returns(283)
        for short, skip in ((True, 0), (False, 21)):
            cfg = PortfolioSpec.parse(basket(short, skip))

            def replay(r, cfg=cfg):
                return run_portfolio(market(r), cfg).history

            assert_prefix_invariant(replay, data, [248, 253, 255, 278])
            history = replay(data)
            first = history[252]["detail"]
            self.assertAlmostEqual(sum(abs(d["weight"]) for d in first.values()), 0.04)
            self.assertAlmostEqual(
                first["A"]["return"], (1 + data.A.iloc[1 : 253 - skip]).prod() - 1
            )
            self.assertTrue(any(p["fills"] for p in history))
            self.assertEqual(
                any(min(p["positions"].values()) < 0 for p in history), short
            )
        bad = basket()
        bad["forecast"]["rules"][0]["params"]["skip"] = 1
        with self.assertRaises(ValueError):
            validate_spec(bad)


class Replay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        with get_session() as db:
            user = register_user(db, "momentum@example.com", "secret12")
            cls.uid = user.id
            cls.headers = {"Authorization": "Bearer " + create_token(user)}
            cls.other = {
                "Authorization": "Bearer "
                + create_token(register_user(db, "other-mom@example.com", "secret12"))
            }

    def test_scan_cutoff_and_owner(self):
        panel = market(returns(600)[["A"]])
        client = app.test_client()
        url = "/api/research/momentum-scan"
        data = {"symbol": "A", "source": "yahoo"}
        with patch(
            "src.platform.http.forecast_routes.panel_for_request", return_value=panel
        ):
            a = client.post(url, json=data, headers=self.headers)
            self.assertEqual(a.status_code, 200, a.text)
            self.assertEqual(a.json["train_bars"], 480)
            self.assertEqual(a.json["trial_count"], 49)
            panel.close.iloc[480:] *= 100
            b = client.post(url, json=data, headers=self.headers)
            self.assertEqual(a.json["cells"], b.json["cells"])
            self.assertEqual(
                client.post(
                    url, json={**data, "train_bars": 481}, headers=self.headers
                ).status_code,
                422,
            )
            self.assertEqual(
                client.post(url, json={**data, "strict": "false"}).status_code, 400
            )
            self.assertEqual(
                client.get(
                    f"/api/analytics/runs/{a.json['run_id']}", headers=self.other
                ).status_code,
                404,
            )
            report = client.post(
                "/api/research/regime-report", json=data, headers=self.headers
            )
            self.assertEqual(len(report.json["history"]), 480)
            self.assertEqual(report.json["through"], a.json["through"])

    def test_paper_single_and_basket(self):
        spec = compile_natural_language("time series momentum TCS lookback 5 hold 3")[
            "spec"
        ]
        frame = market(returns(51)).frame("A")
        result = batch(frame, spec)
        self.assertTrue(result.fills)
        assert_prefix_invariant(
            lambda f: batch(f, spec).equity_curve.to_dict("records"), frame, [5, 9, 32]
        )
        with get_session() as db:
            sid = start_paper_session(
                db,
                self.uid,
                frame,
                spec,
                initial_capital=1e6,
                slippage=0,
                market_meta={"dataset_timeframe": "1d"},
            ).id
        for n in (8, 1, 42):
            with get_session() as db:
                view = step_paper_session(db, db.get(PaperSession, sid), frame, bars=n)
        self.assertEqual(result.fills, view["fills"])
        self.assertTrue(
            compile_natural_language("xs momentum short TCS INFY")["spec"][
                "constraints"
            ]["allow_short"]
        )
        panel = market(returns(280))
        client = app.test_client()
        with patch(
            "src.platform.http.forecast_routes.panel_for_request", return_value=panel
        ):
            payload = {"spec": basket(), "source": "yahoo"}
            test = client.post("/api/backtest/dsl", json=payload, headers=self.headers)
            self.assertEqual(test.status_code, 200, test.text)
            start = client.post("/api/paper/start", json=payload, headers=self.headers)
            self.assertEqual(start.status_code, 200, start.text)
            url = f"/api/paper/{start.json['session']['id']}/step"
            stepped = []
            for n in (100, 100, 54, 26):
                step = client.post(url, json={"bars": n}, headers=self.headers)
                self.assertEqual(step.status_code, 200, step.text)
                stepped.extend(step.json["session"]["equity_curve"][-n:])
            self.assertEqual(stepped, test.json["portfolio"]["history"])
