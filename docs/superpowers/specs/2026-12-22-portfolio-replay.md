# Shared cash replay — 2026-12-22

Carver, *Systematic Trading*, ch. 9–12, 14 and Appendix D. Daily IN equities,
one share per block, INR. Both `/api/backtest/dsl` and `/api/paper/start`
accept e.g.:

```json
{
  "builtin_id": "builtin_ewmac_trend",
  "source": "yahoo", "timeframe": "1d", "lookback": 750,
  "symbols": ["INFY", "TCS"], "initial_capital": 100000,
  "portfolio": {
    "preset": "dynamic", "method": "explicit", "idm": 1.1,
    "weights": {"INFY": 0.5, "TCS": 0.5},
    "instruments": [{"symbol":"INFY","group":"IT"},
                    {"symbol":"TCS","group":"IT","start":"2024-04-01"}]
  }
}
```

* Membership dates are inclusive `start`, exclusive `end`. Earlier data
  can warm estimators. Out-of-universe targets are zero; exits still need a
  later eligible quote. No redistribution of absent members' risk. Default
  `equal` weights and `auto` IDM use S6a fits; alternatives `handcrafted`,
  seeded `bootstrap`, or explicit weights summing to one. Portfolio data
  cannot use a shared CSV. Membership and corporate-action histories are
  caller/provider assumptions, not a survivorship-free point-in-time feed.
* The S5c sizing rule uses current daily risk and prior fit inputs. Scale
  unconstrained exposure to the account cap before integer rounding and
  inertia. Reduce before increasing, including on reversals. Check post-cost
  gross exposure and cash at decision and again at next open or next close.
  When the batch is unaffordable, bisect a common multiplier on increases,
  truncate toward zero and reprice all fees. Skip uneconomic odd-lot sales
  that would require borrowing. Default per-side commission .001, slippage
  .0005. A configured India scenario replaces commission; symbol identifies
  the security for DP grouping. No borrow interest or live execution.
* Only an observed open can fill a next-open order; no current close signal
  is used at the open. A missing execution event leaves the intent pending.
  Retained marks are for valuation only; stale holdings block increases.
  Drawdown, stop, take-profit and directional exits override reviews.
  Trade P&L uses average entry. Cumulative attributed net P&L = signed net
  cash flows including costs + signed marked position. Turnover is gross
  traded mid-price notional in INR. No terminal liquidation.
* `asset_allocator` replaces the forecast with constant +10, EWMA span 144,
  long-only without leverage, last scheduled weekday close each week.
  Supply known `holidays` as ISO exchange dates; default Monday–Friday.
  A data outage never retroactively moves the review. `effective_target`
  scales requested annual risk by planned vs desired gross, capped at one;
  it is an estimate, not realized volatility. `gross_exposure` is marked
  absolute holdings / equity. Daily risk continues between reviews.
* Last review checks use `4 × 16 × daily ICV / (target × W × IDM × Fmax/10)`
  with Fmax 10 for allocator and 20 otherwise. Annual round-trip limit =
  annual SR budget / round-trip SR cost, at the target order size (minimum
  one). Dynamic budget is `expected_sr` (default .4) / 3; allocator and
  `semi_auto` use .08. Semi-auto X=4 warns above .01 per trip.
* Paper persists the funded account, fills, peak, pending orders, fee state
  and consumed observations under the session lease. Incoming data extend
  the saved prefix. Fixed capital is not available for paper.
* Signed-in portfolio backtests apply the owner's walk-forward holdout
  lock. A range that still includes reserved bars is rejected. Later
  revisions of those reserved bars stay excluded; a development-only
  replay keeps the same bars.

Offline benchmark: `test_s6b_portfolio_replay.sample(1260) * 3`, seed 23,
five explicit .20 weights, IDM 1, zero inertia, CNC fee scenario, ₹25,000.
`run_portfolio` on the prepared panel took 2.37 s for 1,260 sessions and
3,693 fills on the Linux Python 3.12 development machine. Excludes feed,
HTTP and persistence; not a provider latency guarantee.
