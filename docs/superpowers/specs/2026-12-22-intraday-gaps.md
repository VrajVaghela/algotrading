# Opening gap simulation — 2026-12-22

Run `builtin_buy_on_gap` or `builtin_opening_momentum` at `/api/backtest/dsl`
or `/api/paper/start`. Manual simulation only. Supply independent, timestamped
15m, 30m or 60m bars labeled at interval start, on the NSE 09:15–15:30 IST
grid. Studio uses 1,500 hourly bars; provider limits may prevent adequate
warm-up on shorter intervals. Daily OHLC cannot demonstrate intraday fills.

## Observation
Chan, *Algorithmic Trading*, chapters 4 and 7. At 09:15 IST observe only
the opening price. Compare with prior session low/high, prior MA20 and
sample standard deviation σ of 90 completed close returns. Require 91
complete clean observed sessions. The calendar follows observed dates;
missing entire sessions cannot be distinguished from exchange holidays.
Reject openings more than 20% from yesterday's close as a quality precaution.

- Buy on gap: select up to ten most negative `(open−low)/low < −σ` with
  open above MA20. Break ties by symbol.
- Opening momentum: buy above `high × (1 + 0.1σ)`. Only when shorts are
  enabled, sell below `low × (1 − 0.1σ)`.

## Execution
The v2 Spec uses one rule, `sizing.mode: percent_equity` (80 by default)
divided equally across selected symbols, whole shares and no leverage.
`execution` requires `execution_session: intraday_open_close`, `product: MIS`,
`cost_preset: india_mis`, `fill: next_close`, fractional `open_impact` and
`close_impact` (defaults 10 and 5 bps), and `deadline` in 13:00–15:10 IST.
The two impact rates replace generic slippage, in addition to half spread
and the unverified statutory MIS scenario.

Queue entry for the first later bar with positive volume, nonzero range and
an eligible close, strictly before the planned exit. With hourly bars the
earliest fill is 11:15 IST. Precommit at observation to the last bar end
strictly before the deadline (14:15 IST for hourly bars and a 15:10 IST
deadline). Risk exits can advance that plan only to a later executable
event. Missing or locked exit: retain the position, alert and block new
entries. A truncated sample never creates a fictitious liquidation.

Per Chan Example 7.1, directional gross return = sign × (exit−entry)/entry;
100→102 returns +2% long and −2% short before fees. Paper persists the same
clock, outstanding intents and alerts as the backtest. No live or EOD cron.
