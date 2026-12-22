# S2a — bounded history and as-of quality (2026-12-22)

`GET|POST /api/marketdata/ohlcv` accepts `source`, `provider`, `symbol`, `timeframe`,
`start`, `end`, `lookback`, `limit` and `adjusted`. Naive times are IST; a date-only end
includes that session. `count` and `meta.coverage` describe the loaded bars before the response
tail limit. A partial series reports its actual range, session count and shortfall. No data
returns 422; unavailable reads or deadline expiry return 503; invalid input returns 400.
Non-finite JSON numbers become null.

Yahoo requests adjusted OHLC by default. When both closes are present apply
`Adj Close / Close` to **all four** legs in adjusted mode and discard Adj Close otherwise.
Unadjusted here means provider mode, not proof of original pre-split prices. Legacy sessions
without a setting retain unadjusted mode. CSV and broker basis is unknown. Do not translate
adjusted simulated quantities into broker orders. Action dates and retrieval vintage document
what the provider returned, not what was known historically. Current membership can bias results.
See Chan, *Quantitative Trading* ch. 3 and *Algorithmic Trading* ch. 1.

History planning uses 240 daily observations/year for Yahoo period selection, up to 10y/max.
Broker calendar-day windows (1/5/15/30/60 minutes, daily) are bounded by
[Kite](https://forum.kite.trade/t/historical-data/15503) 60/100/200/200/400/2000 and
[Angel](https://smartapi.angelone.in/docs/Historical) 21/100/200/200/400/2000
(21 keeps one-minute requests under 8,000 records). Walk backward with one overlapping day;
deduplicate identical observations, reject conflicts and fail on a missing chunk. Per-process
read spacing is 0.34 s for Kite, 1.81 s for [Angel](https://smartapi.angelone.in/docs/RateLimit).
Retry transient reads at most twice, never login or orders. A shared 45 s cooperative deadline
includes pacing and I/O. Oversized requests return 413: 5,000 bars, 25 symbols, grid 50,
12 folds, 500 MC/bootstrap samples each, 500,000 bar-symbol evaluations including nested fits.
Mock Yahoo processing for 5,000 bars (two returned) took 42 ms on Linux x86-64, Python 3.12.3;
this excludes network latency.

Quarantine malformed OHLC, negative volume, missing/zero equity volume, weekend or supplied
holiday rows, repeated stale prints, flat ranges moving ≥1.9%, overnight opening gaps >20%,
and close returns >10 sample standard deviations from the previous 60-return mean (20 minimum,
standard deviation floor 1e−8). Missing/zero index volume alone is informational. Calendar gaps
are warnings, not proof of missing trades. These heuristics cannot confirm a split, a trading
halt or a holiday. No interpolation or retrospective clearance: the next clean observation
can resume signals; action confirmations do not relabel past rows. Invalid OHLC is inspectable
but rejected for simulation. Backtest, paper replay and share previews keep the observed
print for audit, but they do not mark, stop, exit or size from a `tradable=false` bar.
Tests: `tests/test_s2a_history.py`.
