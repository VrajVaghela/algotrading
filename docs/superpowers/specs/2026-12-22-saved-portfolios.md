# Saved portfolio definitions and run snapshots — 2026-12-22

Authenticated paths under `/api`. All lookups, including linked watchlists,
strategies, sessions and prior runs, use the authenticated owner.

* `GET/POST /portfolios` lists or creates a definition. Use `name` and
  the [shared replay inputs](2026-12-22-portfolio-replay.md). `GET/PUT/DELETE
  /portfolios/<id>` reads (including run IDs), replaces or archives it.
  `portfolio.request` contains the resolved input, not a mutable strategy ID.
* `POST /watchlists/<id>/to-portfolio` copies membership with optional
  forecast settings. Defaults: EWMAC trend, equal weights, auto IDM, ₹100,000
  and 500 adjusted Yahoo daily bars. No feed lookup during conversion.
* `POST /portfolios/<id>/backtest` or `/checks` runs the saved system with
  optional data selectors. Both execute the whole simulation so rounded
  feasibility, realized risk and costs refer to actual simulated fills.
  `GET /portfolios/runs/<run_id>` returns the original report and inputs.
  Repeating either POST with only `{"run_id": 123}` rebuilds the panel from
  its exact flagged observations, dates, provider metadata and the original
  validated inputs, independent of later edits or provider availability.
  A changed fee card or snapshot format blocks replay. Each rerun is a new
  record; reading a result never recomputes it.
* `POST /paper/start` with only `{"portfolio_id": 123}` uses the saved
  settings for simulation. A conditional write serializes session creation
  and deletion. While an associated session is active or stepping, DELETE
  returns 409. Existing sessions retain their original inputs after edits.

Carver, *Systematic Trading*, ch. 11–12, 14: compare budgeted round trips
to `252 × sum(abs(filled shares)) / (2 × sum(abs(daily shares held)))`.
No holdings means unknown speed. Annual SR drag uses the **last review**
round-trip cost, not a historical average. Realized annual volatility is
the S3 sample standard deviation of daily net returns × √252; the effective
sizing target uses the separate ×16 convention. Short samples are noisy.

Storage: `init_db` creates `portfolios` and `portfolio_runs` on SQLite or
PostgreSQL and idempotently adds nullable `paper_sessions.portfolio_id`.
Existing rows have no link. Rollback: deploy the prior app leaving the
additions unused. Before removing the column or tables, stop linked
sessions and archive the snapshots; deletion of a definition intentionally
preserves run history.
