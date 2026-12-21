# Volatility advice and single-strategy protection — 2026-12-22

Carver, *Systematic Trading*, chapters 9 and 13, tables 14, 25, 26 and 38;
Chan, *Algorithmic Trading*, chapter 8 (CPPI).

## Risk scenarios

`POST /api/risk/vol-target-advice` takes `expected_sr` (annual, net of
costs) or an owned `significance_id` and a `shrinkage` column (defaults to
`single_is`). The latter reads the stored Table 14 adjusted Sharpe, not the
raw backtest ratio. Set `profile` to `systematic`, `allocator` or `semi_auto`.
Use Table 25 for systematic, 26 otherwise; `negative_skew` selects the
printed lower column where available (not defined for allocator). Interpolate
linearly from zero through the printed rows, clamp at the highest row,
then apply `personal_cap` (annual fraction). Nonpositive Sharpe gives zero.
Table 38 turnover is guidance, not an estimate fitted to your data.
No strategy or trading session changes on calculation.

`POST /api/risk/cppi-preview` takes chronological `returns` in fractions,
`initial` INR (100), `drawdown` D (.2), `multiplier` f (3) and `leverage`
L (1). Each step sets H = max(previous peak, current equity E), floor =
(1−D)H, exposure = min(L max(E,0), f max(E−floor,0)). Add exposure × next
net return to E; cash earns zero. No sharing gains between strategies.
Returns above the floor are not guaranteed; a gap can exhaust the cushion.

## Optional Studio protection

Add any subset to a single-symbol daily v2 spec under `protection`:

```json
{
  "cppi": {"drawdown": 0.2, "multiplier": 3},
  "trail": {"x": 4},
  "vix": {"threshold": 20, "action": "half", "max_age_days": 3,
          "observations": [{"date":"2025-01-02","published_at":"2025-01-02T15:31:00+05:30","value":22}]}
}
```

- CPPI caps the forecast's gross position at the completed close, using
  actual equity and sizing leverage. Recheck increases after costs and gaps.
- After actual entry, track completed highs (long) or lows (short). A close
  entry ignores pre-entry extremes. Use close × EWMA daily return volatility
  in points; refresh only on a change greater than 25%. Ratchet the stop
  toward the position at extreme ∓ xσ. A close touching or passing it queues
  a later exit; no claim of a fill at the stop or intrabar price ordering.
- Provide `^INDIAVIX` observations with strictly increasing zoned publication
  timestamps. At 15:30 IST use only published values, selecting the newest
  observation date. At or above threshold target `flat` or `half` (rounded
  toward zero). Missing or stale by calendar date blocks increases. Recheck
  at the fill (09:15 IST for next open); a new restriction can veto increases
  but never adds a trade retrospectively.

Protection is simulation and paper only. Shared portfolios, intraday, v1
and broker execution cannot use it. The strategy snapshot pins the dated
input; existing paper checkpoints retain the peak, pending order and stop
and filter state. No schema changes. Stop protected sessions before downgrading
to code that doesn't enforce these controls.
