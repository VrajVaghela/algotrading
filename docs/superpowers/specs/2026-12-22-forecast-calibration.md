# S5a · Daily rule calibration

Carver, *Systematic Trading*, chs. 7–8 and appendices B/D (Table 49).
`POST /api/forecast/scalar-estimate` takes market selectors, `symbols` (or a
private `watchlist_id`), `vol_span` (default 36) and a `rules` array.
For example, use `{"source":"csv","timeframe":"1d","symbol":"ABC","rules":[{"type":"ewmac","params":{"fast":16,"slow":64}}]}`.
Use an independent provider for multiple instruments. CSV requires declared or
stored daily cadence. Signed-in results have an owner-scoped analytics run ID.
This endpoint is diagnostic, not a position or execution signal.

On a completed daily close P, r = P / prior P − 1; variance starts with
the first valid r² and updates as αr² + (1−α) prior variance, α = 2/(span+1).
Daily σ is its square root. Missing or ineligible closes do not bridge returns;
zero volatility blocks rules dividing by it. No future value initializes a fit.

- `ewmac`: (EMA_fast − EMA_slow) / (Pσ). Wait for the slow span. For fast
  2/4/8/16/32/64 and slow 4×fast, omitted scalar means respectively
  10.6/7.5/5.3/3.75/2.65/1.87. Other pairs require `scalar:"auto"` or a
  positive number.
- `breakout`: close minus midpoint of trailing `lookback` closes (default 40),
  divided by their range, EMA-smoothed with span max(1, round(lookback/4)).
  Zero range blocks. Default scalar is auto.
- `no_rule_long` is +10. `dsl_condition` takes `params.indicators`, `long`
  and/or `short` predicates. Long only = +10, short only = −10, otherwise 0.
  Position-dependent predicates are not forecasts.
- `carry_equity`: clip 30 × (dividend_yield − funding) / (16σ) to ±20 on
  the first eligible close each exchange week and hold between reviews.
  Each input is an annual fraction, a sorted array of availability records
  `{"date":"2024-01-02","value":0.015}`, or a map from symbol to either.
  No inferred yield, backfill or cross-sectional demeaning. Negative carry
  alone would imply flat for a long-only account.

Already scaled rules (constant, DSL and carry) only accept scalar 1.
Automatic calibration at t uses 10 / pooled mean absolute raw value through
t−1, requiring 250 valid symbol-observations and a nonzero denominator. A
single scalar applies across instruments for that rule at t. Clip each output
to ±20 forecast points. Fit dates exclude the current close. A blocked
forecast is null with a reason, not a synthetic zero forecast.
