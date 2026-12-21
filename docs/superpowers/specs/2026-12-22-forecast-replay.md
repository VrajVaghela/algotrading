# Single-symbol forecast replay — 2026-12-22

`POST /api/forecast/preview` accepts the same selectors as `/api/backtest/dsl`.
For example, use `{"builtin_id":"builtin_ewmac_trend","source":"csv","timeframe":"1d"}`
with daily data. `builtin_ewmac_breakout_combo` adds a 40-session breakout;
its automatic calibration needs 250 earlier valid observations after warm-up.
The preview reports decisions, including blocked observations, and records
signed-in trials against the same holdout family as research.

```json
{
  "version": 2,
  "universe": {"symbols":["RELIANCE"], "timeframe":"1d"},
  "forecast": {"rules":[{"type":"ewmac","params":{"fast":16,"slow":64}}],
               "weights_method":"equal", "fdm":"auto", "vol_span":36},
  "sizing": {"mode":"volatility_target","value":20,"max_leverage":1},
  "execution": {"fill":"next_open","capital_mode":"loss_only","inertia":0.1},
  "constraints": {"allow_short":false}
}
```

`forecast` implies v2. V1 and binary strategies keep their original replay.
Current close and daily EWMA risk may inform only a later fill. The combined
forecast uses prior-only fits. Absent directional filters pass; false entry
or true exit forces that side flat. Size in INR using annual target / 16,
price × daily sigma and forecast / 10. `compounding` uses marked equity;
`loss_only` caps that budget at net funding; `fixed` keeps initial funding
for research. There are no external transfers in this simulator. Hard
exposure limits still use actual equity. Adjusted prices imply simulated
adjusted units, not executable raw shares.

At the next open or next close reduce before increasing, with no growth
beyond the queued quantity. Include spread, slippage and commission or
the selected fee scenario when checking available cash. Track average
entry basis on adds and realize partial closes separately. Shorts require
simulated borrow. No live execution. Paper checkpoints persist consumed
observations (at most 5,000, no silent truncation), pending decision,
cash, shares, sizing capital and peak under the session lease. Refit on
the original prefix after restart, even when the provider window rolls.

References: Carver, *Systematic Trading*, ch. 7–11, App. D;
Chan, *Quantitative Trading*, ch. 3 (out-of-sample and look-ahead checks).
