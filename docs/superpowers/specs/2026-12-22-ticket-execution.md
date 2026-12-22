# S11c — In-session ticket execution

Approved live tickets may send one order between 09:20 and 09:30 IST on a
regular NSE cash session. `POST /api/ops/tickets/<run_id>/execute` requires
JSON `confirm_live: true`. `GET /api/ops/cron/execute` uses the same
`CRON_SECRET` rules as the daily planner and stays off unless
`OPS_EXECUTE_CRON=1` and `BROKER_STATIC_EGRESS=1`.

The ticket binds session, account, symbol, side, maximum quantity, decision
bar, spec hash and limit versions. Later bars cannot change that frozen
quantity. Execution-time checks may only shrink or block it. Dynamic sizing,
ATR stops and v2 stay blocked unless `BROKER_LIVE_DYNAMIC=1`. Portfolios,
MIS, shorts and unprotected broker forms stay blocked. Kite MARKET orders
send `market_protection=-1`. Angel algo MARKET orders have no supported
protected form.

Both entry points reconcile first, reserve S10c limits, persist a tagged
pending intent, recheck the kill switch, then call `#10`
`submit_and_reconcile`. There is no AMO and no late catch-up. The response
records the difference between the fill and the simulated next open.

Owner `POST /api/ops/arm` can time-limit auto-execution of a still-proposed
ticket. Omit `until` to arm through 09:30 IST on the next NSE session.
Disable with `armed: false`. Quotes must be from the current session.

Verification: `PYTHONPATH=tests python -m unittest test_s11c_tickets`.
No live orders.
