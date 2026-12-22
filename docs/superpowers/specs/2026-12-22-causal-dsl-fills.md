# S2c — DSL execution clock

Inputs are chronological OHLCV, a validated Strategy Spec, capital and simulated
costs. At a completed, eligible close evaluate predicates on the actual book.
Queue at most one decision. At the next bar, consume it using only the open
(`next_open`) or at the following close (`next_close`), before taking a new
decision. A rolling paper feed waits for a completed candle to replay its events.
No intrabar stop or gap execution is inferred. A final intent stays pending.

Freeze quantity and any ATR distance when deciding. Cap quantity at available
cash divided by impacted price including commission. Buy and cover pay
`price × (1 + slippage + half_spread)`; sell and short receive the corresponding
minus price. Stops and profit targets use actual entry price. Directional return
is `side × (close / entry − 1)`, where a short has side −1. Explicit short
permission models simulated borrow (no borrow fee or availability model).
SELL and COVER only exit their respective side. Conflicting entries stay flat.
An exit takes precedence and suppresses same-bar reentry. Paper persists predicate
edges, pending quantity, stops, peak and halt state alongside cash and positions.

V1 without explicit timing preserves same-close replay and end liquidation, with
a bias warning. No saved runs are migrated. The simulator does not authorize live
orders; the existing broker path still requires confirmed fills. ADX now uses
one implementation: larger positive directional move only, ties zero, Wilder
EWMA `alpha=1/period, adjust=False` for TR, DM and DX, zero for undefined ratios.
This can change historical ADX signals.

References: Chan, *Quantitative Trading*, ch. 3 (look-ahead bias, pp. 51–52,
59); *Algorithmic Trading*, ch. 1 (backtesting and execution assumptions).
