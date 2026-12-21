# S2b — aligned market panels and watchlist simulations (2026-12-22)

`POST /api/marketdata/panel` accepts either a list of distinct `symbols` or a saved
`watchlist_id` belonging to the authenticated user, plus the [history selectors](2026-12-22-market-history.md).
The `symbols` order is preserved. `index` is the sorted union of IST timestamps, not a
reconstructed trading calendar. Limits: 25 instruments, 500 bars by default, at most 5,000
per instrument **and** in the union, one 45 s deadline. On Linux x86-64, Python 3.12.3,
aligning 25 × 5,000 injected observations took about 1 s without network or backtests.

`close[symbol]`, `available[symbol]` and `tradable[symbol]` are arrays aligned with `index`.
Missing or invalid OHLC yields null prices and false masks. Observed but quarantined prices
can be available without being tradable. No carry-forward marks are synthesized.
`Panel.returns()` is `close[t] / close[t−1] − 1` only where both adjacent union observations
exist. `Panel.frame(symbol)` returns the instrument's own bars with quality flags.
Provider failures appear under `meta[symbol].error`; no usable series returns 422 or 503.

`POST /api/watchlists/<id>/run` runs one independent strategy and risk state per actual
instrument history. Each result has a provider and metrics or an error. This is not an
allocation, shared-capital portfolio or broker operation. Only explicit CSV watchlist replay
can reuse a single series across labels; the response marks `shared_series` and warns users.
Independent multi-symbol panels reject this source even when selected through `auto`.

The deterministic NumPy fixtures in `data/synthetic.py` return time-major arrays. Random walks
accumulate independent innovations; trends add linear drift. Euler OU updates by
`θ(μ − y) + ε`, giving approximate half-life `ln(2)/θ` (13.86 steps at 0.05).
The pair has `Y = βX + OU`; independent daily GBM log increments have mean
`(drift − volatility²/2)/252` and standard deviation `volatility/√252`.
These are controls, not trading signals. See Chan, *Quantitative Trading* ch. 3 (look-ahead
and survivorship) and *Algorithmic Trading* ch. 2 (stationarity and mean reversion).
Offline checks: `tests/test_s2b_panel.py`, including the served Studio click handler.
