# Forecast weights and target preview — 2026-12-22

`POST /api/forecast/handcraft` takes a symmetric unit-diagonal `correlations`
matrix in rule order. Optional `groups` partitions zero-based indices. With
more than three unequal candidates, repeatedly group the highest mean
pairwise correlation (stable input order on ties). Floor negatives, round
to 0/.5/.9 for Table 8 only, reverse the permutation and multiply local
weights through the hierarchy. Inspect `detail` for each grouping. Warn on
pairs above .95. Optional `sharpes` adjust local weights before normalization:
interpolate Table 12 at the difference from the group mean clipped to ±.5.
Use A with `known_cost: true`, B for `years > 10`, otherwise C (no change).
Source: Carver, *Systematic Trading*, ch. 4.

FDM = clip(1/√(wᵀHw), 1, 2.5) on the unrounded, nonnegative matrix.
The preview is a static assumption, not a historical fit. Historical runs
use prior paired capped values, centered within instrument before pooling
cross-products. Below 30 pairs or with undefined correlations, use 1 for
automatic FDM and equal weights for automatic handcraft; explicit weights
must already sum to one. A positive-weight unavailable rule blocks the
combined signal. One rule has automatic FDM 1.

With `forecasts`, cap each input to ±20 and cap the weighted sum × FDM
again. An optional `account` takes INR `capital`, fractional `annual_target`,
`price`, daily fractional `sigma` and current whole `position` (default 0).
Divide capital × annual target by 16, then by price × sigma. Multiply by
combined forecast / 10, instrument weight and IDM. Default long-only, 1×
gross; optional `cash` constrains incremental purchases **before costs**.
Round to nearest whole share (ties away from zero), recheck hard bounds.
Hold inside or on 10% of the target; forced exits override this band.
This is a sizing explanation, not a fill or broker instruction.
Source: Carver, ch. 7–11 and App. D.
