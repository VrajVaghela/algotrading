# S11b — Daily plans and paper automation

After the NSE cash close, `POST /api/ops/daily-run` with
`{"session_id":123,"mode":"semi"|"paper_auto"}` reconciles first, then
records eleven INR steps from the same engine that produced the decision:
account, cash vol, prices, instrument vol, forecasts, combined, vol scalar,
subsystem, portfolio target, rounding, trade. V1 percent-equity sessions
leave Carver fields null. FX is skipped. Inputs, as-of and results are
stored per step. See Carver, *Systematic Trading*, Ch. 15.

Paper auto may advance **one** completed daily bar, and only when the
session already holds the previous exchange session. Missed days are not
caught up. Semi never steps a live book and never submits a broker order.
A live proposal is a read-only replay of the warmed completed bar.

The pinned calendar is `NSE-CM-2026` from circulars CMTR71775, CMTR72260,
CMTR72349 and CMTR76941. Weekends, listed holidays and unverified years
fail closed. Special Sunday sessions keep their published hours. The
weekly allocator runs only on the last cash session of the ISO week.
Gap/MIS sessions stay manual.

Quality checks require today’s close, the previous session, a tradable
unlocked bar, and no same-day corporate action. Unknown basis and
adjusted simulation prices are warnings. Unique
`(owner, target, session_date, phase)` plus a 90-second lease make retries
idempotent. A finished run is returned unchanged even if later prices
revise.

`GET /api/ops/cron/daily` uses constant-time `Authorization: Bearer
<CRON_SECRET>` and `Cache-Control: no-store`. POST is 405. Absent secret
is 401. SQLite is refused for scheduled work. Vercel schedule is
`30 10 * * 1-5` (16:00 IST). Optional `OPS_WEBHOOK_URL` receives only
`{"event":"daily_plan","status":"..."}`.

Owner-only `GET /api/ops/runs`, `/runs/<id>`, `GET/POST /api/ops/alerts`,
and `POST /api/ops/tickets/<run_id>/approve|reject`. Ticket terms are
immutable. `init_db` creates `ops_targets`, `ops_runs`, `ops_tickets` and
`ops_alerts`. On rollback, disable the cron and retain the tables.

Verification: `PYTHONPATH=tests python -m unittest test_s11b_daily`.
No live orders.
