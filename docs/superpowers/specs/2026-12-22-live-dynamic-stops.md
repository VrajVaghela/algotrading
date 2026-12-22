# S11d — Cap live dynamic sizing and preserve entry stops

Live vol-target, stop-risk and single-name v2 stay off unless
`BROKER_LIVE_DYNAMIC=1`. The existing live gates still apply: allow-listed
user, `confirm_live`, CNC, long-only, one symbol, durable storage and a live
feed. `fixed_shares`, MIS, shorts, portfolios and weekly/monthly ATR stay
blocked. Paper and live share the decision; live still submits a broker
order.

A live BUY is the minimum of the requested shares, any approved ticket
quantity, the S10c check, and
`quantity_from_notional(cash, price, position_size, commission)` with the
authorized cash fraction at most 1. `max_leverage` cannot raise that cash
cap. Missing or stale volatility blocks entry.

The pending intent stores the completed decision bar, ATR inputs and the
stop distance in INR/share. An explicit percentage stop wins over ATR.
On every confirmed BUY fill, including delayed, partial and restarted
settlement, the long stop is the confirmed cumulative VWAP minus that
original distance. ATR is not recomputed at settlement. A breached stop
exits at the first eligible observation. A still-pending BUY cannot add
shares.

Verification: `PYTHONPATH=tests python -m unittest test_s11d_live_dynamic`.
Fake brokers only. No live orders.
