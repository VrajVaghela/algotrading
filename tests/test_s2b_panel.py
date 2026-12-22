"""Offline panel alignment, causal history and owner-scoped watchlist runs."""

import math
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/panel.db")

from causality import assert_prefix_invariant
from src.api_server import app
from src.backtest_engine import run_backtest
from src.platform import limits
from src.platform.auth import create_token, register_user
from src.platform.data.panel import load_panel
from src.platform.data.synthetic import cointegrated_pair, gbm_panel, ou_process, random_walk, trend
from src.platform.db import get_session, init_db
from src.platform.dsl import default_spec
from src.platform.dsl_strategy import DSLStrategy
from src.platform.marketdata.base import MarketDataError


def bars(n=12, slope=1., start="2001-01-01"):
    price = 100. + np.arange(n) * slope
    return pd.DataFrame(dict(date=pd.bdate_range(start, periods=n), open=price, close=price,
                             high=price + 1, low=price - 1, volume=1000.))


def spec():
    return default_spec(indicators=[], entry={"long": "close > 0"}, exit={"long": "false"})


class Align(unittest.TestCase):
    def test_union_missing_gap_and_native_frame(self):
        series = bars()
        panel = load_panel(["A", "B", "C"], frames={"A": series, "B": series.drop([0, 4])})
        self.assertEqual(panel.symbols, ["A", "B", "C"])
        self.assertEqual(str(panel.index.tz), "Asia/Kolkata")
        self.assertTrue(panel.index.is_monotonic_increasing)
        self.assertTrue(panel.close.C.isna().all())
        self.assertFalse(panel.available.C.any())
        self.assertIn("error", panel.meta["C"])
        self.assertEqual(len(panel.frame("B")), 10)
        self.assertTrue(panel.returns().B.iloc[4:6].isna().all())
        self.assertAlmostEqual(panel.returns().A.iloc[5], 105/104 - 1)
        self.assertFalse(panel.tradable.B.iloc[4])
        with self.assertRaises(limits.InsufficientData):
            load_panel(["A", "B"], frames={})

    def test_budget_and_validation(self):
        for symbols in ([], ["a", " A "], "NIFTY", [False], [""]):
            with self.assertRaises(ValueError):
                load_panel(symbols, frames={})
        with self.assertRaises(limits.LimitExceeded):
            load_panel(["A", "B"], lookback=5000, frames={
                "A": bars(2500), "B": bars(2501, start="2015-01-01")})
        with self.assertRaises(ValueError):
            load_panel(["A", "B"], source="csv")
        with patch.dict(os.environ, MARKET_DATA_PROVIDER="csv", MARKET_DATA_SOURCE="auto"):
            with self.assertRaises(ValueError):
                load_panel(["A", "B"])

    def test_prefix_positions_with_new_symbols_and_missing_dates(self):
        def run(data):
            a = data.drop(index=data.index[2::4])
            frames = {"A": a, "B": data}
            if len(data) > 8:
                frames["C"] = data.iloc[8:]
            panel = load_panel(list(frames), frames=frames)
            result = run_backtest(panel.frame("A"), DSLStrategy(spec()))
            # Equity records are captured before legacy end liquidation.
            history = result.equity_curve.set_index("date")[["position_value", "cash", "equity"]]
            return panel.available[["A", "B"]].join(history)
        assert_prefix_invariant(run, bars(), [2, 3, 5, 8, 10])

    def test_seeded_fixtures_and_ou_coefficient(self):
        for generator in (trend, random_walk, ou_process, cointegrated_pair, gbm_panel):
            path = generator(100, seed=9)
            np.testing.assert_array_equal(path, generator(100, seed=9))
            np.testing.assert_array_equal(path[:20], generator(20, seed=9))
            self.assertFalse(np.array_equal(path, generator(100, seed=10)))
        path = ou_process(30, theta=.05, mu=0, initial=1, sigma=0)
        theta = (path[0] - path[1]) / path[0]
        self.assertAlmostEqual(math.log(2)/theta, 13.86, places=2)
        self.assertTrue((gbm_panel(100, seed=5) > 0).all())


class API(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = app.test_client()
        with get_session() as db:
            cls.headers, cls.other = [
                {"Authorization": f"Bearer {create_token(register_user(db, email, 'secret12'))}"}
                for email in ("panel-owner@example.com", "panel-other@example.com")]
        created = cls.client.post("/api/watchlists", headers=cls.headers,
                                  json={"symbols": ["INFY", "TCS", "MISSING"]})
        cls.wid = created.json["watchlist"]["id"]
        cls.path = f"/api/watchlists/{cls.wid}/run"

    def setUp(self):
        def fetch(symbol, **kwargs):
            if symbol == "MISSING":
                raise MarketDataError("Unknown instrument")
            return bars() if symbol == "INFY" else bars(slope=-1.).drop(2)
        self.fetch = self.enterContext(patch("src.platform.marketdata.yahoo.YahooIndiaAdapter.fetch_ohlcv",
                                             side_effect=fetch))

    def test_panel_and_real_runs(self):
        response = self.client.post("/api/marketdata/panel", headers=self.headers,
                                    json={"watchlist_id": self.wid, "provider": "yahoo"})
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json
        self.assertIn("+05:30", data["index"][0])
        self.assertIsNone(data["close"]["TCS"][2])
        self.assertFalse(data["available"]["TCS"][2])
        self.assertIn("error", data["meta"]["MISSING"])
        self.assertEqual(data["meta"]["TCS"]["resolved_provider"], "yahoo")
        response = self.client.post(self.path, headers=self.headers, json={"provider": "yahoo", "spec": spec()})
        self.assertEqual(response.status_code, 200, response.text)
        up, down, error = response.json["results"]
        self.assertEqual(up["provider"], "yahoo")
        self.assertGreater(up["metrics"]["total_return_pct"], 0)
        self.assertLess(down["metrics"]["total_return_pct"], 0)
        self.assertIn("error", error)
        self.assertNotIn("metrics", error)
        self.assertFalse(response.json["shared_series"])

    def test_scope_caps_and_insufficient_data(self):
        for path, body, headers, status in (
            (self.path, {"spec": spec()}, self.other, 404),
            (self.path, {"spec": spec()}, {}, 401),
            ("/api/marketdata/panel", {"watchlist_id": self.wid}, self.other, 404),
            ("/api/marketdata/panel", {"watchlist_id": self.wid}, {}, 401),
            ("/api/marketdata/panel", {"symbols": ["INFY"], "lookback": 5001}, {}, 413),
            ("/api/marketdata/panel", {"symbols": [str(i) for i in range(26)]}, {}, 413),
            ("/api/marketdata/panel", {"symbols": ["INFY", "TCS"], "source": "csv"}, {}, 400),
            ("/api/marketdata/panel", {"symbols": []}, {}, 400),
            ("/api/watchlists", {"symbols": "AB"}, self.headers, 400),
        ):
            response = self.client.post(path, json=body, headers=headers)
            self.assertEqual(response.status_code, status, response.text)
        self.fetch.assert_not_called()
        result = self.client.post("/api/marketdata/panel", json={"symbols": ["MISSING"], "provider": "yahoo"})
        self.assertEqual(result.status_code, 422)

    def test_csv_replay_is_explicit(self):
        with patch("src.api_server.get_data", return_value=bars()), \
                patch.dict(os.environ, MARKET_DATA_PROVIDER="csv", MARKET_DATA_SOURCE="auto"):
            implicit = self.client.post(self.path, json={"spec": spec()}, headers=self.headers)
            self.assertEqual(implicit.status_code, 400)
            result = self.client.post(self.path, json={"spec": spec(), "source": "csv"}, headers=self.headers)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertTrue(result.json["shared_series"])
            self.assertTrue(result.json["warnings"])
            self.assertEqual(result.json["results"][0]["provider"], "csv")

    def test_all_provider_failures_are_visible(self):
        self.fetch.side_effect = limits.ProviderUnavailable("Feed offline")
        response = self.client.post(self.path, headers=self.headers, json={"provider": "yahoo", "spec": spec()})
        self.assertEqual(response.status_code, 503)
        self.assertEqual([row["error"] for row in response.json["results"]], ["Feed offline"] * 3)

    @unittest.skipUnless(shutil.which("node"), "Node required for Studio rendering")
    def test_served_watchlist_success_warning_and_error(self):
        with self.client.get("/") as page:
            self.assertIn('id="watchProvider"', page.text)
            self.assertIn('id="watchNotice"', page.text)
            self.assertIn('id="fillTiming"', page.text)
            self.assertIn('id="costPreset"', page.text)
            self.assertIn('id="reportDrawer"', page.text)
            self.assertIn('id="wfCurve"', page.text)
            self.assertIn('id="robustTable"', page.text)
            self.assertIn('id="estimateScalar"', page.text)
            self.assertIn('id="previewForecast"', page.text)
            self.assertIn('id="previewWeights"', page.text)
            self.assertIn('id="runPortfolio"', page.text)
            self.assertIn('id="convertPortfolio"', page.text)
            self.assertIn('id="replayPortfolio"', page.text)
            self.assertIn('id="runPairLab"', page.text)
            self.assertIn('id="hedgeChart"', page.text)
            self.assertIn('id="loadReversion"', page.text)
            self.assertIn('id="saveSpread"', page.text)
            self.assertIn('id="gapDeadline"', page.text)
            self.assertIn('id="runMomentum"', page.text)
            self.assertIn('id="seasonalHolidays"', page.text)
            self.assertIn('id="view-risk"', page.text)
            self.assertIn('id="previewCppi"', page.text)
            self.assertIn('id="getAdvice"', page.text)
            self.assertIn('id="loadLimits"', page.text)
            self.assertIn('id="paperRisk"', page.text)
            self.assertIn('id="opsReconcile"', page.text)
            self.assertIn('id="dailyRun"', page.text)
            self.assertIn('id="paperParity"', page.text)
        with self.client.get("/app.js") as response:
            script = response.text
        # Execute the served click handler against a small in-memory DOM, without external data.
        harness = """
        const assert = require('node:assert/strict');
        const window = {location:{origin:''}}, localStorage = {getItem: () => 'test'};
        window.matchMedia = () => ({matches:true});
        class Chart { destroy(){} }
        const elements = {};
        const document = {
            addEventListener(){}, querySelectorAll: () => [], querySelector: () => null,
            getElementById: id => elements[id] ??= {
                addEventListener(key, fn){ this[key] = fn; }, classList:{toggle(){}},
                dataset:{}, options:[], value:'', showModal(){}
            }
        };
        let result, sent;
        async function fetch(url, options) {
            if (url === '/api/broker/status') return {ok:true, json:async () => ({})};
            sent = JSON.parse(options.body || '{}');
            return {ok:result.success, json:async () => result};
        }
        """
        checks = """
        (async () => {
            $('opsSession').value = '4';
            result = {success:true,matched:false,issues:['slippage'],history:[{date:'2026-04-17',difference:-10}],
                fills:[{date:'2026-04-17',quantity:1,expected_quantity:1,slippage_bps:100,fee_delta:0}]};
            await $('opsCompare').click();
            assert.match($('opsStatus').textContent,/slippage/);
            assert.match($('opsResults').innerHTML,/100.00 bps/);
            result = {success:false,error:'Session unavailable'};
            await $('opsReconcile').click();
            assert.equal(sent.session_id,4);
            assert.equal($('opsStatus').textContent,result.error);
            assert.equal($('opsResults').innerHTML,'');
            $('dailyMode').value = 'semi';
            result = {success:true,run:{id:9,status:'complete',detail:{quality:[{symbol:'ABC',warnings:['Unknown price basis']}]},
                steps:[{name:'account',result:{cash:100000}},{name:'trade',result:{quantity:10}}],
                ticket:{status:'proposed',intent:{decision:{quantity:10}}}}};
            await $('dailyRun').click();
            assert.equal(sent.session_id,4);
            assert.equal(sent.mode,'semi');
            assert.match($('dailyStatus').textContent,/proposed/);
            assert.match($('dailyResults').innerHTML,/Unknown price basis/);
            assert.equal($('dailyDecision').hidden,false);
            result = {success:true,run:{id:9,status:'complete',detail:{},steps:[],ticket:{status:'approved',intent:{}}}};
            await $('dailyApprove').click();
            assert.equal($('dailyStatus').textContent.includes('approved'), true);
            result = {success:false,error:'Expired ticket or changed session'};
            await $('dailyReject').click();
            assert.equal($('dailyStatus').textContent,result.error);
            $('limitScope').value = 'account';
            result = {success:true,version:2,limits:{position:.2},effective:{position:.2},
                events:[{kind:'limit_block',detail:{session_id:2,stage:'execution',reasons:['order_notional']}}]};
            await $('loadLimits').click();
            assert.equal($('saveLimits').disabled,false);
            assert.match($('limitEvents').innerHTML,/Session 2.*execution.*order notional/);
            result = {success:false,error:'Limits changed'};
            await $('saveLimits').click();
            assert.equal(sent.version,2);
            assert.equal(sent.limits.position,.2);
            assert.equal($('limitStatus').textContent,result.error);
            $('volCap').value = '15';
            $('forecastVol').value = '20';
            result = {success:true,expected_sr:.4,target:.15,adjustments:['Personal cap'],turnover:{4:8}};
            await $('getAdvice').click();
            assert.equal(sent.personal_cap,.15);
            assert.equal($('forecastVol').value,'20');
            assert.match($('stopGuidance').textContent,/4× → 8/);
            $('useAdvice').click();
            assert.equal($('forecastVol').value,15);
            result = {success:false,error:'Invalid profile'};
            await $('getAdvice').click();
            assert.equal($('useAdvice').disabled,true);
            assert.equal($('adviceStatus').textContent,result.error);
            $('cppiReturns').value = '[-0.5]';
            result = {success:true,history:[],final:{equity:70,breached:true},warnings:['Gap']};
            await $('previewCppi').click();
            assert.match($('cppiResults').innerHTML,/Breach/);
            result = {success:false,error:'Invalid drawdown'};
            await $('previewCppi').click();
            assert.equal($('cppiResults').innerHTML,'');
            assert.equal($('cppiStatus').textContent,result.error);
            $('riskReturns').value = '[[0.1],[0.2],[0.3]]';
            $('riskHalf').checked = true;
            const allocation = {weights:[.4],gross:.4,idle_cash:.6,volatility:.1,growth:.02};
            const scenario = {success:true,train_bars:2,period:'monthly',excluded:1,binding:['gross_cap'],warnings:[]};
            result = {...scenario,constrained:allocation,unconstrained:allocation,iterations:10,penalty:2,
                residual:1e-9,condition:1,ridge:0,alternatives:{equal_vol:allocation}};
            await $('compareRisk').click();
            assert.equal(sent.half,true);
            assert.match($('riskStatus').textContent,/Half Kelly/);
            assert.match($('riskResults').innerHTML,/equal vol/);
            $('riskCandidate').value = '[1]';
            $('riskBudget').value = '10';
            result = {...scenario,best:{historical:.5,empirical:.25},one_period_bound:.5,
                curve:[{factor:1,violations:['simulated_drawdown']}]};
            await $('stressRisk').click();
            assert.equal(sent.budget,.1);
            assert.equal($('growthPlot').hidden,false);
            assert.match($('riskResults').innerHTML,/simulated drawdown/);
            result = {success:false,error:'Solver did not converge'};
            await $('solveKelly').click();
            assert.equal($('growthPlot').hidden,true);
            assert.equal($('riskResults').innerHTML,'');
            assert.equal($('riskStatus').textContent,result.error);
            $('momentumSymbol').value = 'TCS';
            $('momentumStride').value = 'strict';
            const training = {success:true,through:'2025-04-15',train_bars:600,excluded:150,warnings:['Diagnostic only']};
            const cell = {lookback:5,hold:5,r:.7,n:30,p:.02};
            result = {...training,horizons:[5],cells:[cell],selected:cell};
            await $('runMomentum').click();
            assert.equal(sent.strict,true);
            assert.match($('momentumStatus').textContent,/600 sessions.*150 excluded.*5\\/5/);
            assert.match($('momentumTable').innerHTML,/✓ 0.70.*n 30/);
            result = {...training,history:[{date:'2025-04-15',mr_sr:-1,momentum_sr:2,vol_proxy:.15}]};
            await $('runRegime').click();
            assert.equal($('regimePlot').hidden,false);
            assert.match($('momentumStatus').textContent,/reversal -1.00.*15.00%/);
            result = {success:false,error:'Insufficient training sample'};
            await $('runMomentum').click();
            assert.equal($('regimePlot').hidden,true);
            assert.equal($('momentumTable').innerHTML,'');
            assert.equal($('momentumStatus').textContent,result.error);
            $('pairSymbols').value = 'TCS, INFY';
            $('pairTransform').value = 'log';
            result = {success:true,method:'cadf',transform:'log',sample:{bars:100,gaps:1,dropped:3},
                tests:[{y:'<TCS>',x:'INFY',lag:2,nobs:97,statistic:-3.1,reject_5pct:false,
                    critical:{'5%':-3.4},variance_ratio:{k:2,ratio:1,z:0}}]};
            await $('runPairLab').click();
            assert.deepEqual(sent.symbols,['TCS','INFY']);
            assert.equal(sent.lag,null);
            assert.match($('pairStatus').textContent,/log.*100 matched bars.*3 excluded/);
            assert.match($('pairTable').innerHTML,/&lt;TCS&gt;.*Do not reject.*-3.100 · 2 · 97.*-3.400/);
            assert.match($('pairNotes').textContent,/does not prove/);
            $('pairMethod').value='johansen';
            $('pairMethod').change();
            result = {success:true,method:'johansen',sample:{bars:200},symbols:['A','B'],
                rank:1,tests:[],anchor:0,vectors:[[1,-1.5]],history:[{rank:1,spread:5,vector:[1,-1.5]}]};
            await $('runPairLab').click();
            assert.equal(sent.method,'johansen');
            assert.equal(sent.lag,1);
            assert.match($('pairStatus').textContent,/Trace rank at 5%: 1/);
            assert.match($('pairTable').innerHTML,/-1.5000/);
            $('pairMethod').value='normalized';
            $('pairMethod').change();
            result = {success:true,method:'kalman',mode:'normalized',sample:{bars:100},symbols:['A','B'],
                history:[{predicted_beta:1,beta:2,z:-1.5,q:.001,spread:2}]};
            await $('runPairLab').click();
            assert.equal(sent.transform,'levels');
            assert.equal(sent.mode,'normalized');
            assert.match($('pairTable').innerHTML,/Innovation z.*-1.5000/);
            assert.equal($('hedgePlot').hidden,false);
            $('spreadWindow').value='60';
            result={success:true,strategy:{name:'Example',spec:{version:2,universe:{symbols:['TCS','INFY']},
                forecast:{rules:[{type:'pair_spread'}]},sizing:{value:20},execution:{fill:'next_open'}}}};
            await $('saveSpread').click();
            assert.equal(sent.is_public,false);
            assert.deepEqual(sent.spec.forecast.rules[0].params,{method:'kalman',transform:'price',window:60});
            assert.equal($('forecastSymbols').value,'TCS,INFY');
            assert.match($('spreadStatus').textContent,/saved privately/);
            $('pairMethod').value='raw';
            await $('saveSpread').click();
            assert.match($('spreadStatus').textContent,/normalized Kalman/);
            result = {success:false,error:'No matched observations'};
            await $('runPairLab').click();
            assert.equal($('hedgePlot').hidden,true);
            assert.equal($('pairTable').innerHTML,'');
            assert.equal($('pairStatus').textContent,'No matched observations');
            $('portfolioSymbols').value = 'ABC, XYZ';
            $('portfolioMethod').value = 'bootstrap';
            $('portfolioSeed').value = '7';
            result = {success:true, fit:{symbols:['<ABC>'], weights:{'<ABC>':1}, correlations:[[1]],
                      idm:1, source:'table_54', observations:0, warnings:['Proxy only']}};
            await $('previewWeights').click();
            assert.equal(sent.seed, 7);
            assert.deepEqual(sent.symbols, ['ABC','XYZ']);
            assert.match($('portfolioStatus').textContent, /Proxy only/);
            assert.match($('portfolioMatrix').innerHTML, /&lt;ABC&gt;/);
            $('portfolioPreset').value = 'asset_allocator';
            $('portfolioCapital').value = '20000';
            result = {success:true, portfolio:{history:[{equity:20100,cash:100,gross_exposure:.995}],
                      refits:[result.fit]}, warnings:['Weekday calendar only']};
            await $('runPortfolio').click();
            assert.equal(sent.portfolio.preset, 'asset_allocator');
            assert.equal(sent.initial_capital, 20000);
            assert.match($('portfolioStatus').textContent, /gross exposure.*Weekday calendar/);
            const fit = result.portfolio.refits[0];
            $('portfolioWatch').value = '5';
            result = {success:true,portfolio:{id:4,name:'Saved 1',request:{spec:{universe:{symbols:['ABC']}},
                lookback:50,initial_capital:20000,portfolio:{method:'equal',preset:'dynamic',holidays:[],
                    instruments:[{symbol:'ABC'}],seed:9}}}};
            await $('convertPortfolio').click();
            assert.equal(sent.symbols, undefined);
            assert.equal($('portfolioLoaded').textContent, 'Loaded: Saved 1');
            result = {success:true,run_id:12,warnings:[],portfolio:{refits:[fit],
                history:[{equity:100,cash:100,positions:{ABC:0},attribution:{ABC:{pnl:0,cost:0,turnover:0}},
                          requested_risk:.2,effective_target:.09}],
                checks:{ABC:{warnings:['Below minimum capital <guideline>'],max_round_trips:66.67}}},
                tearsheet:{risk:{volatility:.08}}};
            await $('checkSaved').click();
            assert.match($('portfolioRisk').textContent, /20.00%.*9.00%.*8.00%/);
            assert.match($('portfolioAttribution').innerHTML, /66.67.*Below minimum capital &lt;guideline&gt;/);
            await $('replayPortfolio').click();
            assert.equal(sent.run_id,12);
            result = {success:false, error:'No daily history'};
            await $('runPortfolio').click();
            assert.equal($('portfolioAttribution').innerHTML, '');
            assert.equal($('portfolioStatus').textContent, 'No daily history');
            await $('previewWeights').click();
            assert.equal($('portfolioMatrix').innerHTML, '');
            assert.equal($('portfolioStatus').textContent, 'No daily history');
            setSpec({version:2});
            assert.equal($('fillTiming').value, 'next_open');
            $('forecastSource').value = 'csv';
            $('forecastSymbols').value = 'ABC';
            $('forecastRules').value = '[{"type":"breakout"}]';
            result = {success:true, as_of:'2024-12-20', forecast_units:'points',warnings:[],
                      rules:[{id:'<br>', method:'auto', units:'range', prior_count:30,
                              symbols:{ABC:{blocked:'Need 250 prior observations'}}}]};
            await $('estimateScalar').click();
            assert.deepEqual(sent.symbols, ['ABC']);
            assert.match($('scalarStatus').textContent, /As of 2024-12-20/);
            assert.match($('scalarResults').innerHTML, /&lt;br&gt;/);
            assert.match($('scalarResults').innerHTML, /Need 250/);
            assert.match($('scalarResults').innerHTML, /30 prior/);
            result = {success:false, error:'Expected daily bars'};
            await $('estimateScalar').click();
            assert.equal($('scalarResults').innerHTML, '');
            assert.equal($('scalarStatus').textContent, 'Expected daily bars');
            $('forecastFdm').value = 'auto';
            $('forecastVol').value = '20';
            $('forecastCapital').value = 'fixed';
            $('forecastWeights').value = 'equal';
            result = {success:true, spec:{version:2, universe:{symbols:['ABC']}, forecast:{rules:[]},
                      sizing:{value:.2}, execution:{capital_mode:'fixed'}},
                      history:[{inputs:{as_of:'2025-01-01'}, forecast:10, target:100, delta:5, reason:'rebalance'}]};
            await $('previewForecast').click();
            assert.equal(sent.spec.sizing.value, .2);
            assert.equal(sent.source, 'csv');
            assert.equal($('paperStartBtn').disabled, true);
            assert.match($('forecastStatus').textContent, /Target 100 shares/);
            assert.equal($('forecastCharts').hidden, false);
            result = {success:false, error:'Bad forecast inputs'};
            await $('previewForecast').click();
            assert.equal($('forecastCharts').hidden, true);
            assert.equal($('forecastStatus').textContent, 'Bad forecast inputs');
            $('reversionTemplate').value = 'builtin_xs_linear_mr';
            const xs = {version:2,universe:{symbols:['TCS','INFY']},forecast:{rules:[{type:'xs_linear_mr'}]},
                sizing:{value:20},execution:{fill:'next_open',capital_mode:'compounding'}};
            result = {success:true,builtin:[{id:'builtin_xs_linear_mr',name:'Neutral basket',spec:xs}]};
            await $('loadReversion').click();
            assert.equal($('forecastSource').value,'yahoo');
            assert.match($('forecastStatus').textContent,/Neutral basket loaded/);
            result = {success:true,spec:xs,portfolio:{history:[{pending_intent:{},gross_exposure:.77,
                detail:{TCS:{reason:'rebalance',residual:10}}}]},fills:[{},{}]};
            await $('previewForecast').click();
            assert.equal(sent.spec.constraints.allow_short,true);
            assert.match($('forecastStatus').textContent,/2 fills.*77.00%.*Target net ₹10.00/);
            const seasonal = {...xs,forecast:{rules:[{type:'april_reversal'}]}};
            setSpec(seasonal);
            assert.equal($('seasonalControls').hidden,false);
            $('seasonalHolidays').value = '2024-03-29, 2024-04-01';
            result = {...result,spec:seasonal,seasonal:{cost_inr:20,net_return:.02,sparse:1,decisions:[
                {start:'2023-03-31',end:'2024-03-28',next_session:'2024-04-02',ranks:['TCS','INFY'],outcome:'seasonal_rebalance'}]}};
            await $('previewForecast').click();
            assert.deepEqual(sent.portfolio.holidays,['2024-03-29','2024-04-01']);
            assert.match($('seasonalResults').innerHTML,/2024-04-02.*2023-03-31.*TCS, INFY/);
            assert.match($('forecastStatus').textContent,/Net 2.00%.*costs ₹20.00.*1 sparse/);
            $('forecastSource').value='csv';
            await $('previewForecast').click();
            assert.equal($('seasonalResults').innerHTML,'');
            assert.match($('forecastStatus').textContent,/independent instruments/);
            const gap = {version:2, universe:{symbols:['TCS'],timeframe:'60m'},constraints:{allow_short:false},
                forecast:{rules:[{type:'buy_on_gap'}]},sizing:{value:80},execution:{product:'MIS',fill:'next_close',
                execution_session:'intraday_open_close',open_impact:.001,close_impact:.0005,deadline:'15:10'}};
            setSpec(gap);
            assert.equal($('gapControls').hidden,false);
            assert.equal($('fillTiming').disabled,true);
            result = {success:true,spec:gap,portfolio:{history:[{pending_intent:{},gross_exposure:0,detail:{}}]},
                fills:[{symbol:'TCS',action:'BUY',decision_date:'2024-05-07T09:15:00+05:30',
                        date:'2024-05-07T11:15:00+05:30',costs:{brokerage:20,slippage:5}}]};
            await $('previewForecast').click();
            assert.equal(sent.timeframe,'60m');
            assert.equal(sent.spec.execution.open_impact,.001);
            assert.match($('forecastStatus').textContent,/09:15 IST.*11:15 IST.*₹25.00/);
            $('forecastSource').value='csv';
            await $('previewForecast').click();
            assert.match($('forecastStatus').textContent,/Yahoo intraday/);
            $('targetScenario').value = '{"correlations":[[1]]}';
            result = {success:true, weights:[1], warnings:[], fdm:1, combined:10,
                      target:{target:1000, delta:0, reason:'inertia'}};
            await $('previewTarget').click();
            assert.deepEqual(sent.correlations, [[1]]);
            assert.match($('targetStatus').textContent, /Target 1000 shares · Delta 0/);
            assert.match($('targetDetail').textContent, /inertia/);
            result = {success:false, error:'Invalid matrix'};
            await $('previewTarget').click();
            assert.equal($('targetDetail').textContent, '');
            assert.equal($('targetStatus').textContent, 'Invalid matrix');
            setSpec({version:1});
            assert.equal($('fillWarning').hidden, false);
            assert.equal($('costPreset').disabled, true);
            assert.equal(state.currentSpec.execution, undefined);
            $('fillTiming').value = 'next_close';
            $('fillTiming').change();
            assert.equal($('fillWarning').hidden, true);
            showFillSummary({fill:'next_close', fills:[], pending_intent:{action:'BUY'}});
            assert.match($('fillSummary').textContent, /Pending: BUY/);
            assert.equal($('costPreset').disabled, false);
            $('costPreset').value = 'india_mis';
            $('costPreset').change();
            assert.equal($('costPreview').hidden, false);
            result = {success:true, costs:{detail:{cash:23, bps:15, breakdown:{stt:3}}}};
            await $('previewFees').click();
            assert.equal(sent.product, 'india_mis');
            assert.match($('costResult').textContent, /₹23.00 total/);
            result = {success:false, error:'Invalid shares'};
            await $('previewFees').click();
            assert.equal($('costResult').textContent, 'Invalid shares');
            result = {success:true, tearsheet:{
                risk:{max_drawdown_pct:-10, longest_underwater:1}, rate:{daily_deduction:0},
                daily:[{date:'2025-01-01', drawdown_pct:0, rolling_sharpe:null}],
                symbols:{}, monthly:{'2025-01':-.02}, yearly:{'2025':-.02}, warnings:['<short>']
            }};
            await $('studioReport').click();
            assert.equal(sent.spec.execution.fill, 'next_close');
            assert.match($('reportCalendar').innerHTML, /class="loss">-2.00/);
            assert.match($('reportWarnings').innerHTML, /&lt;short&gt;/);
            assert.match($('reportStatus').textContent, /1 sessions/);
            state.paperSessionId = 55;
            result = {success:false, error:'Insufficient history'};
            await $('paperReport').click();
            assert.equal(sent.paper_session_id, 55);
            assert.equal($('reportBody').hidden, true);
            assert.equal($('reportStatus').textContent, 'Insufficient history');
            $('wfTrain').value = '252';
            result = {success:true, trial_count:6, windows:[], stitched_equity:[{date:'2025-01-02',equity:99}],
                      holdout:{id:42, state:'locked', first_date:'2025-02-01', last_date:'2025-03-01'}};
            await $('walkForwardBtn').click();
            assert.equal(sent.train_bars, 252);
            assert.match($('wfStatus').textContent, /locked: 2025-02-01.*6 family trials/);
            assert.equal($('wfResults').hidden, false);
            window.confirm = () => true;
            result = {success:true, bars:10, metrics:{total_return_pct:3}};
            await $('claimHoldout').click();
            assert.deepEqual(sent, {holdout_id:42});
            assert.match($('holdoutResult').textContent, /10 bars/);
            result = {success:true, trials:[{id:1, family:'abcdef', error:'Invalid period'}]};
            await $('trialHistoryBtn').click();
            assert.match($('trialHistory').textContent, /Invalid period/);
            result = {success:false, error:'Too few bars'};
            await $('walkForwardBtn').click();
            assert.equal($('wfResults').hidden, true);
            assert.equal($('wfStatus').textContent, 'Too few bars');
            $('priceNull').checked = true;
            result = {success:true, gaussian:{n:63,z:1.645,p:.05}, assumptions:['IID only'],
                      simulations:{bootstrap:{valid:4,failed:1,ci95:[-.4,1.2]}},shrinkage:{}};
            await $('significanceBtn').click();
            assert.deepEqual(sent.nulls, ['bootstrap','prices']);
            assert.match($('robustTable').innerHTML, /4 valid, 1 failed/);
            assert.match($('robustNotes').textContent, /IID only/);
            $('optGrid').value = '{"rsi.period":[2,5]}';
            result = {success:true, assumptions:[], trial_count:3, holdout:{state:'locked'},
                      axes:[{key:'rsi.period',values:[2,5]}], matrix:[[-1,1]], selected:[0,1],
                      members:[{}], errors:[], forecast:[{date:'2025-01-02',forecast:1}],label:'spike'};
            await $('sensitivityBtn').click();
            assert.match($('robustTable').innerHTML, /✓ 1.00/);
            assert.match($('robustStatus').textContent, /3 family trials.*spike/);
            result = {success:false,error:'Invalid block length'};
            await $('significanceBtn').click();
            assert.equal($('robustStatus').textContent, 'Invalid block length');
            assert.equal($('robustTable').innerHTML, '');
            assert.equal($('directionPreview').hidden, true);
            state.watchlistId = 1;
            $('watchProvider').value = 'csv';
            result = {success:true, warnings:['Shared replay'], results:[
                {symbol:'INFY', provider:'csv', metrics:{total_return_pct:3}},
                {symbol:'TCS', provider:'csv', error:'<unavailable>'}
            ]};
            await $('runWatchBtn').click();
            assert.equal(sent.source, 'csv');
            assert.equal(sent.spec.execution.fill, 'next_close');
            assert.equal(sent.spec.execution.cost_preset, 'india_mis');
            assert.match($('researchTable').innerHTML, /INFY · csv/);
            assert.match($('researchTable').innerHTML, /3\\.00/);
            assert.match($('researchTable').innerHTML, /TCS · csv: &lt;unavailable&gt;/);
            assert.equal($('watchNotice').hidden, false);
            assert.equal($('watchNotice').textContent, 'Shared replay');
            $('watchProvider').value = 'yahoo';
            result = {success:false, error:'Provider busy'};
            await $('runWatchBtn').click();
            assert.equal(sent.provider, 'yahoo');
            assert.equal(sent.source, 'live');
            assert.equal($('watchNotice').textContent, 'Provider busy');
            assert.doesNotMatch($('researchTable').innerHTML, /INFY/);
        })();
        """
        subprocess.run(["node", "--unhandled-rejections=strict"], input=harness + script + checks,
                       text=True, check=True, timeout=10)
