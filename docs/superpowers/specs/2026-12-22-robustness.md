# S4b · Uncertainty and parameter stability

Both research POSTs take the DSL and market selectors, simulation costs and
owner-scoped development partition from [S4a](2026-12-22-walk-forward.md).
These are research diagnostics, not approvals or evidence of future returns.
No test reads the locked tail. A report counts one observed strategy or one
trial per grid cell, not every null draw or forecast replay.

## `/api/research/significance`

Chan, *Algorithmic Trading*, ch. 1, Table 1.1; *Quantitative Trading*, ch. 3.
For daily net excess returns x, z = √n × mean(x) / sample_std(x), and
p = erfc(z / √2) / 2. Subtract the funded annual rate / 252 (default .05
annual); intraday and self-financing excluding interest deduct zero. Constant
returns have no defined Sharpe or p. The Gaussian approximation assumes IID
returns and does not correct for fitting, serial correlation or multiple tests.

Pass `seed` (nonnegative integer), `draws` (1–500), and a `nulls` array:

- `bootstrap` (default): resample contiguous daily blocks with replacement
  (`block_length`, default 5), truncate to n. Report annual Sharpe percentile
  interval [2.5%, 97.5%] and empirical fraction ≤0, not a null p-value.
- `prices`: retain the initial candle. Sample whole OHLC / previous-close
  vectors with associated volume, chain prices on the original timestamps and
  rerun the Spec. This empirical alternative loses serial dependence; it
  does not perform Pearson four-moment matching.
- `entries`: uniformly redistribute spare bars between and around fixed
  ordered trade durations. Preserve sides, delayed fills, non-overlap and a
  scheduled final close where applicable. Recompute sizing and costs using
  the same simulated book. Require next-bar fills, percent equity or fixed
  shares and no stop, target or drawdown constraints. Both simulation nulls
  require tradable candles. Compare simulated annual net Sharpe ≥ observed;
  p = (hits+1)/(valid+1). Failed/undefined draws are counted, not scored;
  no valid draws means no p. The combined work cap includes all draws.

Carver, *Systematic Trading*, chs. 3–4, Table 14: rough history in years
is (2 / annual Sharpe)² for positive Sharpe. Illustrative multipliers for
single IS/OOS are .25/.75, bootstrap IS/OOS .60/.75, handcrafted IS without
and with Sharpe .70/.65. These are heuristics, not confidence bounds.

## `/api/research/sensitivity`

Use `param_grid` with one or two increasing numeric arrays (≤50 cells).
Scores use the selected walk-forward objective on `train_bars` only (default
80% of development). `selection: "best"` maximizes the score; `"smooth"`
maximizes the mean of the center and valid adjacent cells, including diagonals,
with row-major tie breaks. Plateau = mean of valid neighbors excluding the
peak / positive peak. At least .8 is stable, below .5 a spike; undefined with
no neighbors or a nonpositive peak. Invalid cells are null and logged.

`ensemble: true` averages aligned unit target directions of valid members
around the selected center including itself, **not** performance. At each
decision use the queued side or current exposure when no change is queued.
Each preview starts flat after training with warm indicators. Forecasts do
not place orders, change the selection or nominate a frozen holdout winner.
