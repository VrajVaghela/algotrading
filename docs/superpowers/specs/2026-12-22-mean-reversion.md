# Daily mean reversion — 2026-12-22

Use `builtin_zscore_mr`, `builtin_bollinger_mr` or `builtin_xs_linear_mr`
with daily selectors at `/api/backtest/dsl` or `/api/paper/start`. New
entries use completed closes for a later open (or simulated next close).
Templates use Yahoo adjusted research prices. No live orders.

## Single names
Following Chan, *Algorithmic Trading*, ch. 2–3, compare today's close with
the mean and sample standard deviation of the previous `lookback` closes
(default 20). Linear raw forecast = −z, default scalar 10. Bands enter at
z below −`entry_z` or above +`entry_z` (default 1), exiting long on reaching
zero from below, short from above. Overshoots exit first. Hold ±10 or set
`scale_in:true` for −10z/entry_z capped at ±20. Single-name templates do
not short by default.

Both rules accept `lookback:"half_life"` and optional `max_hold` in bars or
`"half_life"`. Regress changes on lagged levels with an intercept using
`fit_window` prior prices (default 60). Use rounded −ln(2)/slope clipped to
5–250 for negative slopes. Invalid fits cannot start a signal. Hold duration
freezes at signal entry; an expiry emits a flat forecast before re-entry.
This counts signal bars, not elapsed time waiting for an executable fill.

## Cross-section
Chan ch. 4: at the close, take each eligible simple return r, subtract it
from the contemporaneous mean and divide by the sum of absolute deviations.
Require eligible membership and tradable observations at both endpoints.
Ties go flat. Fewer than two observations cannot start a rebalance. The
universe is a user snapshot; historical membership is not inferred.

`xs_linear_mr` is a standalone dollar allocation, not an individual volatility
forecast. Use a single `gross` fraction (default .8), capped by account
leverage. Round weights × budget / price to shares. Require both sides for
nonzero gross and absolute net no larger than one largest block notional.
Recheck neutrality, executable prices, membership, fees and buying power at
the fill. Reject the entire batch if any required leg cannot participate;
do not independently shrink or clip legs. A risk exit closes the group.
The per-leg detail reports return, weight, target residual INR and reason.
Borrow availability and financing are not modeled; simulated positions are
not overnight CNC shorts.
