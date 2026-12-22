# S3a — INR equity cost scenarios

`src/platform/analytics/india_costs.json` pins an NSE resident retail scenario
based on the [Zerodha public rate card](https://zerodha.com/charges/). The date is
the model vintage, not a claim of historical validity. It applies consistently to
all simulated dates. No contract-note verification, account discounts, trade
classification, auto square-off, borrow fees or live eligibility are implied.
Use CNC for delivery; MIS estimates intraday fees, not an executable product.

For each buy or sale apply slippage and half-spread once to the reference price.
On the resulting traded notional, apply side-specific STT, buy-only stamp duty,
exchange, SEBI, capped brokerage and GST on the last three. Round cumulative
components half up to paise per order, charging only the incremental change on
split fills. Delivery DP includes GST and is charged once per account and ISIN
on the first sale of each IST day. Each independent DSL replay has its own
single-instrument account. Paper sessions persist the fee vintage and daily
charge state; a changed vintage requires a new simulation. The preset replaces
commission. The `costs` on each fill itemize impact already in the price and
charges debited separately from cash.

For previews `qty` is shares per block. Price two orders at `qty × expected_order_blocks`
and divide by block count, so flat charges are amortized. Basis points are
`10,000 × round-trip cash per block / (buy × qty)`. Cost in Sharpe units is
`cash per block / (16 × daily_icv)` where `daily_icv` is daily INR volatility
of a block. Annual drag fraction uses round trips per year, not side count.
References: Carver, *Systematic Trading*, ch. 12, “Calculating the cost of trading”;
Chan, *Quantitative Trading*, ch. 3, “Transaction Costs”.
