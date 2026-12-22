# Studio operating guide

## First session

1. Start the local app as described in the [README](../README.md). Leave broker execution and scheduled orders off. Register a local account. Use separate databases for tests, practice and operations.
2. In **Journal → Strategy fit**, try one hour per day, beginner, growth, ₹100,000 capital, ₹100 daily instrument cash volatility, 10% drawdown tolerance and a 0.4 expected Sharpe. These are example inputs. Review the assumptions and any capital warnings. Enter an example symbol before loading the template. The recommendation is recorded. Loading the EMA template requires a separate click.
3. In **Studio**, check the universe, daily cadence, long-only rules, sizing and next-open fills. Use the same symbol in the data picker. Save a private copy. Use a historical CSV for a first replay, with date, open, high, low, close and volume. Inspect gaps, price basis, fees and turnover.
4. In **Research**, run walk-forward selection with a small grid. Inspect the development windows, sensitivity and significance. Freeze your choice before opening the holdout. Save the exact selected spec. A repeat holdout test requires a reason and contaminates the earlier result. Keep the trial history.
5. In **Paper**, start a simulation, step through bars and compare the order log with the equity curve. Save the session ID. In **Risk**, inspect the benchmark, drawdowns and limits. Use **Portfolio** for a shared cash book. Basket proposals and pairs remain simulations.
6. For forward practice, use a distinct daily paper session with the matching instrument, unadjusted live data and initial settings. After the regular close, use **Ops → Daily plan** in Semi mode for a session already stepped through today. Paper auto can advance one due bar from the previous trading day. Inspect the calendar, decision, costs, quantity, limits and reconciliation. Skipped days require review.
7. In **Journal**, review the session ID, complete the operating questions and save. Tag a note `highlight` to flag it for the period report. Export a month such as `2026-12` or quarter such as `2026-Q4` in HTML or JSON. Reports group recorded events by IST. Forward returns use same-day marks. Saved research covers its own simulated dates. Editable notes can change the commentary. Keep exports private.

## Evidence and operating controls

The checklist uses the authenticated owner, exact normalized strategy, instrument, initial capital, commission, slippage, half-spread and a server-bound broker account. Configure ownership before collecting evidence. Each dedicated account uses the matching `KITE_OWNER_ID` and `KITE_ACCOUNT_ID` or Angel equivalents. A numeric Studio user ID identifies the owner. With automatic selection, Kite is checked first. Use one dedicated account per owner.

- Forward practice requires at least 28 days elapsed in a single matching session, a mark in each of the last four seven-day intervals and a mark within five days. The search covers 45 days. Marks count only for a live data source processed on that same IST date at or after 15:30. Historical replay cannot fill missing weeks.
- Inspect divergence, any outstanding order, current costs, turnover capacity, minimum capital, account limits and authenticated broker identity. Document significance or record an explicit acknowledgement with a reason. A holdout must still be uncontaminated. Changing the spec or account invalidates the match.
- Review account permissions, cash settlement, broker terms, connections and power backup. Keep an independent broker contact, tested restore procedure and a stop plan. Agree in advance how to handle losses and missed sessions. Record planned exceptions before acting.
- With `REQUIRE_GO_LIVE_CHECKLIST=1`, incomplete evidence blocks a live session start, arming and new ticket execution. Otherwise the live start response lists gaps. Neither mode overrides the independent execution controls.
- The operator provides `CNC_FEE_LIMITS_JSON`, a JSON object keyed by `kite` or `angel`. Each entry needs `version`, `source`, ISO dates `effective` and `expires`, `verified` set to true and `max_side_rate`, a conservative all-in per-side cost fraction. The commission allowance must cover it. Missing, expired or unverified entries block submission. Simulation presets cannot supply this evidence.

## Dispatch boundary

Local SQLite supports research and paper use. Live sessions require a durable PostgreSQL ledger and dedicated account. New submissions require the authorized user, session confirmation, server switch, approved or time-limited armed ticket, matching account and limits, verified API policy, static egress, current session calendar, verified open market, fresh liquid quote with circuit bounds and a protected order form. Execution is restricted to the next regular session from 09:20 inclusive to 09:30 exclusive IST. Stale approvals expire. Use the daily ticket workflow. A session step cannot authorize an order.

The bundled adapters currently verify a profile without returning affirmative market-open evidence. Dispatch therefore stays blocked even with credentials. Leave `BROKER_LIVE_ENABLED`, `BROKER_LIVE_DYNAMIC`, `BROKER_STATIC_EGRESS`, `BROKER_API_POLICY_VERIFIED` and `OPS_EXECUTE_CRON` off in local practice. Mocked tests exercise the protected submission path. They do not establish broker compatibility or operational approval.

## Stop and recovery

1. Stop the session immediately if its state is uncertain. Disable new submissions and scheduling. An emergency stop can be recorded without a reason. Add a follow-up note once safe. Stopping leaves holdings and outstanding broker orders in place.
2. Preserve the database, deployment version, calendar, session ID, ticket number, intent tag and audit records. Keep tokens and personal account identifiers out of notes. Never clear pending rows or resend after a timeout.
3. Check the broker's independent order history, settled holdings, cash and partial fills. Use **Ops → Reconcile** or **Reconcile order** on a stopped session. A cancellation request can race a fill. Recheck until terminal and compare cumulative quantities, fees, entry price and stops.
4. For storage failure, restore a consistent backup in isolation with routing and scheduling disabled. Compare all intents since the backup against broker records before resuming. Escalate unresolved discrepancies to the account operator. Keep execution off while cash, risk limits, broker identity or positions disagree.
5. Record the outcome in the journal. Revalidate data freshness, next trading day, API policy and evidence before considering a new plan. Never reuse expired approvals.

## Reproduce the offline checks

Run from the project root in a clean environment without credentials. In PowerShell use a disposable database.

```powershell
$env:DATABASE_URL = 'sqlite:///' + ($env:TEMP -replace '\\','/') + '/' + [guid]::NewGuid() + '.db'
$env:BROKER_LIVE_ENABLED = '0'
$env:OPS_EXECUTE_CRON = '0'
python -B -m unittest discover -s tests
```


### Verification record

On Windows with CPython 3.12.6, the integrated S11d checkout at `de9b0fd` passed 319 tests before the journal work. The completed S12 run passed 333 tests in 112.4 seconds on a disposable SQLite database with simulated broker responses. The suite duration covers many requests. It does not measure a single hosted request deadline.

Browser checks at 1440 and 390 CSS pixels covered sign-up, a note, strategy fit, loading a template, paper stepping, checking evidence, HTML export and logout. All nine tabs fit the phone viewport. Live API access, real orders, a production PostgreSQL deployment and four weeks of actual forward observations were outside this offline check.
