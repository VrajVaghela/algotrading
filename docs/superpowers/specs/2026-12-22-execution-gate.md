# S1.5 — execution integration gate (22 December 2026)

Baseline `6b196a4`: 105 offline unittest cases passed on Python 3.12.3. No broker
connection, live deployment or order is required to run the suite.

## Simulation

Resolve the v1 spec and request risk overrides before deciding eligibility. Backtest and
paper use the same sizing and stop hooks. For INR equities, daily target shares =
`equity × annual target fraction / (16 × daily ATR)` at forecast 10 (Carver, *Systematic
Trading*, ch. 9–10; ATR is an approximation). Stop-risk shares = `equity × risk_pct /
(100 × stop distance)` (Chan, *Quantitative Trading*, ch. 6). Distance in INR/share is
the explicit percentage of price when positive, otherwise ATR times the multiplier.
Leverage caps the request; available cash after entry impact and fees caps a long fill.
A supplied half-spread, including zero, overrides the spec.

Only provider fetch intervals, explicit replay intervals and upload metadata establish
cadence. Fail mismatches, missing or coarse inputs for ATR, not unrelated sizing modes.
Use the prior completed session's daily ATR on intraday bars; warm-up means zero shares.
Persist entry protection, equity peak and halt across steps. The legacy v1 simulation
still fills at the decision close; S2c owns timing changes. Prefix tests compare as-of
state before end liquidation, including adversarial future prices and timestamps
(Chan, *Quantitative Trading*, ch. 3).

## Broker boundary

Live means a separately confirmed, allow-listed, credentialed, single-symbol v1 long-only
CNC session with durable PostgreSQL and a live feed, never merely a provider selection.
Reject non-percent-equity sizing, ATR stops and unsupported execution policies at start
and before new orders. An eligible BUY uses whole shares floored from cash × allocation ×
`(1 − commission)` divided by price. Risk may request an exit but never simulate one.

Claim one lease; commit a unique tagged intent and completed-bar watermark before I/O.
Verify ownership again before sending. On uncertainty reconcile by ID or tag, never
resend. Book just `Δquantity` at `Δ(cumulative quantity × VWAP) / Δquantity`; missing
prices or mismatched evidence require reconciliation. The outcome atomically stores
book, status and lease release. Pending lookups do not authorize new trades and remain
available with new submissions disabled. They need no candles or signals. Record the
observation time of a delayed fill; mark at the confirmed cumulative average price on
a new delta and otherwise preserve equity. Do not advance the completed-bar watermark.

Stop revokes the sender lease and durably disables trading before checking the broker.
It does not cancel a broker order. On unresolved evidence, report the pending order;
the owner can repeat Stop or Step to reconcile it. The dedicated stopped-session lease
never enters `stepping` and cannot authorize a submission or return to `active`.

The nullable `paper_sessions.step_lease` upgrade is idempotent on SQLite and PostgreSQL.
Rollback: disable submission, reconcile outstanding orders, stop workers and retain the
column and metadata when rolling back code. Never revert to an unfenced sender.
`frontend/` is authoritative; mirror it to `public/` and run `python3 -m unittest discover -s tests`.
