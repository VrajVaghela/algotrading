# Prior-only portfolio weights — 2026-12-22

Carver, *Systematic Trading*, ch. 4, ch. 11 and Appendix C. Run the
forecast strategy at instrument weight and IDM one for each independent
daily series. The default per-system initial capital is ₹100,000, commission
0.1% and slippage 0.05% per side; an explicit fee scenario replaces the
commission. Exclude warm-up, gaps and incomplete rows, with no end
liquidation. Use sorted symbols and only complete observations **before**
the fit date. Freeze the result between readiness thresholds and the first
observation of each new calendar year.

* Equal or Table 8 handcrafted allocations use the same instrument
  diversification calculation as bootstrap. Use net subsystem correlations
  after 30 varying observations. Otherwise use price-return correlations
  (off-diagonals × 0.7 for dynamic rules, unchanged for standalone +10).
  Without these, Table 54 assumes one country, .80 for matching explicit
  `industries` labels, .70 otherwise. Label each proxy. Floor negatives for
  IDM = clip(1 / √(wᵀHw), 1, 2.5); report the original matrix.
* Bootstrap uses equal weights until 100 prior varying observations. Divide
  returns by prior sample standard deviations, then draw 100 seeded blocks,
  each `floor(n/10)` contiguous aligned rows. Report zero-based starts.
  Estimate sample covariance C and mean μ within each draw. Add ridge
  `max(1e-12, .01 × λmax(C))` to the diagonal.
* Minimize ½xᵀCx − μᵀx over x ≥ 0 by projected gradient from zero, step
  `1/L` for regularized L = λmax. Require `||L(x − projection(x − ∇/L))||∞
  / ||μ||∞ ≤ 1e-7` within 3,000 iterations. Fail the entire fit on
  nonconvergence. Normalize each solution to sum one, then average.
  All-nonpositive means use disclosed equal weights for that draw or,
  if true of the whole prior sample, the entire fit.

This is a historical allocation preview. The portfolio is selected by
the caller; the data are not a survivorship-free historical universe.
Signed-in previews apply the owner's walk-forward holdout lock and fit
only development bars, matching forecast preview. Later revisions of
reserved holdout bars stay excluded.
