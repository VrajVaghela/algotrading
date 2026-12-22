# S4a · Walk-forward selection and one-use holdouts

Motivation: Chan, *Quantitative Trading*, ch. 3 (look-ahead and data snooping);
*Algorithmic Trading*, ch. 1 (backtesting); Carver, *Systematic Trading*,
ch. 3 (fitting). Trial warnings are policy, not corrected probabilities.

`POST /api/research/walk-forward-v2` takes the DSL market selectors, execution
costs, `param_grid` (e.g. `{"rsi.period":[10,14,21]}`), `mode` (rolling or
expanding), `train_bars` T ≥252, `folds` K ≤12, `objective` and `penalty`.
The authenticated development set has N = floor(4 × bars / 5) observations.
Anonymous exploration uses all observations without creating a holdout.

For j = 0 … K, b[j] = T + floor(j × (N−T) / K). Train on [0,b[j]) or
[b[j]−T,b[j]); test on [b[j],b[j+1]) with at least ten bars. The legacy
endpoint uses T = floor(N × train_ratio), minimum 20, K = n_windows−1,
and accepts `anchored` as expanding. These tests no longer overlap or drop
the remainder. Train indicators and sizing history warm the test, not its
cash book, pending intents, entry edges or risk state. The precommitted
fold close flattens with execution costs. Test capital carries forward once:
stitched return = product(1 + test return) − 1.

Rank by annualized `net_sr` (default), `gross_sr`, `calmar` (CAGR / absolute
drawdown), `return_dd` (total return / absolute drawdown), or
`cost_penalized_sr` (gross Sharpe − penalty × estimated annual Sharpe drag;
penalty defaults to 1). Gross adds back actual costs on the same fills.
Degradation is (training score − test score) / |training score|, null for
missing scores and near-zero denominators. A tied grid keeps the first winner.

A signed-in strategy tearsheet creates that lock before the chart, so the
report stops at the development end. After the lock, every signed-in
sizing-preview uses the same development close, including requests that omit
the strategy spec. Fold-end liquidation exits on the last tradable bar.

The unique owner/rule-family/OHLCV fingerprint fixes the cutoff before search.
Rule identity normalizes indicator aliases to types and ignores display labels,
market selectors and searched indicator values. The saved snapshot includes
tradability. Shortened matching previews exclude reserved observations.
This is an experiment boundary, not secrecy for publicly available prices.
`GET /api/research/trials?before=<id>` returns up to 100 private trials.
Failures count; above 20 family trials a warning appears across runs.

The first successful selection freezes the last training winner, execution
settings and objective. `POST /api/research/holdout-test` with `{"holdout_id":1}`
uses that snapshot only. A conditional state update and the result commit
together. Subsequent claims return 409. `rerun:true` requires a nonempty
`reason` and permanently marks all further uses contaminated. A logged prior
full-history preview also precludes a blind claim. Keep original results by
`run_id` using the owner-only analytics endpoint.

`init_db` adds `research_holdouts` and `research_trials` via SQLAlchemy on
SQLite and PostgreSQL; existing tables are unchanged. Roll back application
code without dropping these tables: losing them would reset exposure history.
