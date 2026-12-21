# S3b — Risk and return reports

Use the last observed equity per IST session, not a sum of intraday returns.
The first denominator is initial cash. Returns and annual rates are fractions;
drawdowns are percentages. The legacy drawdown correction takes the minimum
percentage independently of the rupee minimum. Count underwater sessions through
an unrecovered tail. No historical results are rewritten.

* Chan, *Quantitative Trading*, ch. 3: Sharpe = `sqrt(252) × mean(excess) / sample_std(excess)`.
  `funded` subtracts the annual INR cash rate divided by 252; 5% is an assumption.
  Specify a rate known no later than the first observation. `intraday` and
  `self_financing_ex_interest` exclude interest and deduct zero. Long/short alone
  does not imply self-financing. Rolling Sharpe needs 126 trailing observations.
* CAGR uses 252 sessions/year. Sortino uses the RMS negative part of excess
  returns over all sessions. Tail ratio is `abs(q95/q05)`. Undefined ratios
  are null. Compound calendar years and months separately, including partial periods.
* The optional NIFTY 50 comparison uses adjusted Yahoo closes aligned to both
  endpoints of each return. No interpolation or replacement when missing.
  Beta is covariance over benchmark variance; alpha annualizes the mean excess
  residual. Tracking error is annualized active volatility; IR divides annual
  active return by tracking error.
* Carver, *Systematic Trading*, ch. 12: turnover is annualized absolute filled
  shares divided by twice mean absolute shares held across marks. Multiply by
  realized round-trip cost per share divided by `16 × daily_icv` for annual SR
  drag. Daily ICV defaults to retrospective standard deviation of daily close
  changes, for reporting only. Gross adds cumulative fees and price impact
  back without altering fill sizes. Missing historical costs suppress gross.

`research_runs` is a new owner-indexed table, created idempotently by SQLAlchemy
on SQLite and PostgreSQL. Rollback: revert the application and retain the table
for recovery; no existing columns change. Paper reports require a complete
simulated history within the 5,000-bar cap; historical truncated sessions cannot
be reconstructed from the public response.
