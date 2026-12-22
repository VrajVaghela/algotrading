# S11a — Account reconciliation and execution audit

Use a dedicated long-only delivery account with one Studio owner. Match the
operator's numeric `KITE_OWNER_ID` or `ANGEL_OWNER_ID` and pin the corresponding
`*_ACCOUNT_ID` to the broker profile's user ID or client code before starting.
The session stores a fingerprint, not account credentials. Existing unbound
orders retain read-only recovery; they do not grant new trading permission.
`GET /api/ops/health` reports authorized profile checks, never broker payloads.

`POST /api/ops/reconcile` takes `{"session_id":123}`. For live sessions,
settle a pending order by ID/tag even without prices, then compare:

- Opening cash (first bound session's initial INR) plus **all** session cash
  deltas, including stopped sessions, against broker cash to one paisa.
- Confirmed long shares against settled plus T+1 holdings plus signed day
  changes by exchange and symbol. Only settled holdings net of day sales
  and open sell quantities are sellable. No BTST, collateral or margin credit.
- Open IDs and cumulative fills against local reservations. Acknowledgement
  alone does not post shares. Recheck the account before dispatch under the
  owner lock, excluding only that unsent intent.

These are conservative comparisons, not a synchronization service. Deposits,
withdrawals, transferred stock, broker-specific balance updates, changed fees
or a snapshot taken during a fill can disagree with the ledger. A missing
field or discrepancy blocks the next submission. Resolve externally and
reconcile again; do not overwrite the book with broker data.

Only the authorized owner may `POST /api/ops/orders/<id>/cancel` with
`{"session_id":123,"confirm_cancel":true}`. Match the tag and broker account
before marking a cancellation requested. Cancellation is never inferred from
the request response. A timeout requires lookup, not another cancel or order.
Stop and read-only reconciliation remain available when routing is disabled.

`GET /api/ops/divergence/<session_id>` replays archived inputs. Paper starts
flat and reproduces the recorded execution clock and policy changes; a failed
paper reconciliation freezes stepping until matched. Missing or revised data
is not evidence of parity. Live compares each tagged decision to its own
warmed window and pre-decision book. Slippage in bps is
`10000 × (actual / reference − 1)`; live references the decision mark, not
a guaranteed fill. Live fees are estimates and observation times are not
exchange timestamps. See Chan, *Quantitative Trading*, Ch. 3 (look-ahead
and execution assumptions). Liquidity and regime changes are hypotheses.

`init_db` creates `order_audit`; unique keys are owner, account, intent and
transition (including cumulative quantity). Book and fill events commit
together. Retain `fills_json` and the audit table on rollback; disable routing
and resolve every pending order before reverting. No historical order backfill.
Verification: `PYTHONPATH=tests python -m unittest test_s11a_reconciliation`
uses mock accounts and never sends real orders.
