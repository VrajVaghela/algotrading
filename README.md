# AlgoTrader Studio

India-first algorithmic trading platform: describe strategies in natural language, compile them to a safe Strategy DSL, backtest on real OHLCV, and paper trade the same rules — on CSV replay or a live India market-data adapter.

Start with [the operating guide](docs/operations.md) for a paper walkthrough, evidence requirements and recovery procedures. **Local execution defaults to paper.** The bundled broker adapters lack affirmative market-open evidence, so real order dispatch is blocked.

## Features

- **Natural language → Strategy Spec (DSL)** with editable, validated rules
- **Unique strategy library** (curated + saved/community) with fork, like, and tag filters
- **Shared execution engine** for classic strategies, DSL backtests, and paper sessions
- **Auth** (register/login JWT) with per-user strategies, runs, and paper accounts
- **India market data adapters** — CSV replay, Yahoo (free/delayed), Zerodha Kite, Angel One
- **Ops** for reconciliations, daily plans, approval history and protected ticket simulation
- **Journal** for owner notes, immutable decisions, strategy fit, session readiness and IST monthly or quarterly reports
- **Portfolio and risk** for shared cash, forecast targets, allocation constraints, limits and volatility scenarios
- **Risk controls** — stop-loss, take-profit, max-drawdown kill-switch
- **Research** — parameter grid search, walk-forward validation, strategy compare, watchlists
- **Library marketplace** — fork, like, and tag filters
- **Classic backtester UI** preserved (MA, RSI, MACD, Bollinger, VWAP, regime, …)

## Quick start

```bash
pip install -r requirements.txt
cp .env.example .env   # optional; edit secrets locally, never commit .env
python3 main.py serve --port 5000
```

Open `http://localhost:5000`. A clean checkout with no local data uses the bundled sample generator. The development database and user uploads are local.

For a Windows checkout with a virtual environment, run the following in PowerShell from the repository root.

```powershell
.\.venv\Scripts\python.exe -B -m flask --app src.api_server:app run --host 127.0.0.1 --port 5001 --no-reload
```

Open `http://127.0.0.1:5001` for this command.

### Optional LLM refinement

Set `OPENAI_API_KEY` (or `LLM_API_KEY`) to refine NL→DSL via an OpenAI-compatible API. Without a key, the deterministic rule compiler still works.

```bash
export OPENAI_API_KEY=...
export JWT_SECRET=change-me
# optional Postgres later:
# export DATABASE_URL=postgresql+psycopg2://...
```

SQLite at `data/algotrading.db` is for local development and replay. Live sessions and
serverless persistence require a durable PostgreSQL `DATABASE_URL` (otherwise HTTP 503).

## Market data

Paper trading and DSL backtests can use either historical CSV/upload replay or a live/delayed India feed.

| Provider | Env / mode | Notes |
|----------|------------|-------|
| `csv` | default | Existing upload / bundled / sample OHLCV |
| `yahoo` | `MARKET_DATA_SOURCE=live` (no broker keys) | Free, typically delayed; NSE `SYMBOL.NS` |
| `kite` | `KITE_API_KEY` + `KITE_ACCESS_TOKEN` | Zerodha Kite Connect REST |
| `angel` | `ANGEL_API_KEY` + client login/TOTP or JWT | Angel One SmartAPI |

```bash
# Force free delayed India feed for paper/live
export MARKET_DATA_SOURCE=live
export MARKET_DATA_PROVIDER=yahoo
export MARKET_DATA_SYMBOL=RELIANCE

# Or plug in Zerodha (do not hardcode in source)
export MARKET_DATA_SOURCE=live
export MARKET_DATA_PROVIDER=kite
export KITE_API_KEY=...
export KITE_ACCESS_TOKEN=...   # daily token from Kite login
```

Studio Paper view also exposes **Data source / Symbol / Provider** selectors. API bodies accept the same fields:

```json
{
  "spec": { "...": "..." },
  "data_source": "live",
  "provider": "yahoo",
  "symbol": "RELIANCE",
  "timeframe": "1d",
  "lookback": 180
}
```

`GET /api/marketdata/ohlcv?provider=yahoo&symbol=INFY&lookback=1500&adjusted=true`
requests bars, not calendar days. `meta` records provider, price basis, actions, IST coverage,
shortfall and warnings. `limit` trims only the response (default 500); both counts are capped at
5,000. Check `flags` and `tradable` before using a bar. Backtest, paper replay and share
previews keep a quarantined print for audit, but they do not mark, stop, exit or size from it.
`INDIAVIX`, `^INDIAVIX` and `INDIA VIX` are data-only aliases.

Yahoo research defaults to adjusted OHLC; use `adjusted=false` for an unadjusted audit.
Live execution and price-based share previews request unadjusted prices. Broker and CSV
adjustment history is unknown. Provider data can be revised and current membership can
introduce survivorship bias. See `.env.example`, the [adapter guide](docs/superpowers/specs/2026-12-10-india-live-marketdata.md)
and [history contract](docs/superpowers/specs/2026-12-22-market-history.md).

In Research, choose a watchlist history provider to run the current Spec independently
for each symbol. The table identifies the provider and shows any symbol errors. Explicit
CSV replay is labelled as shared; it is not a cross-sectional comparison.

`POST /api/marketdata/panel` with `{"symbols":["INFY","TCS"],"provider":"yahoo","lookback":500}`
returns a sorted IST index and per-symbol closes, availability, signal eligibility and metadata.
Missing observations are null, never filled. An authenticated owner's `watchlist_id` can replace
`symbols`. See the [panel contract](docs/superpowers/specs/2026-12-22-market-panels.md).

## Simulated fills

New Studio drafts, built-ins and v2 Specs use `execution.fill: "next_open"`. Choose
`next_close` for the following close. Backtest and paper replay use the same decisions,
including stops: the last signal can remain pending, and open positions are marked,
not automatically sold. Check `fills`, `position` and `pending_intent` in the result.
Saved v1 Specs without a fill setting retain biased same-close replay. They are not
readiness evidence. Changing the Studio selector explicitly changes the next run.

Shorts require `constraints.allow_short: true` and a short entry rule. They model
simulated borrow only, never delivery or live orders. ADX now uses mutually exclusive
directional moves and consistent Wilder smoothing. See the [execution contract](docs/superpowers/specs/2026-12-22-causal-dsl-fills.md).

### India fee estimates

Choose India delivery or intraday in Studio, or set `execution.cost_preset` to
`india_cnc` or `india_mis` on a next-bar Spec. This replaces proportional commission
in backtests and paper replay. Slippage and half-spread are still paid once per fill.
These are dated research assumptions, not verified broker statements or live products.

`POST /api/research/cost-estimate` with
`{"product":"india_cnc","buy":100,"sell":110,"qty":100,"daily_icv":50,"expected_order_blocks":1}`
returns itemized INR per block, basis points and risk-normalized cost. Omit `product`
for the existing proportional model. See the [fee assumptions](docs/superpowers/specs/2026-12-22-india-costs.md).

## Risk reports

Open **Strategy tearsheet** in Studio or **Paper tearsheet** after stepping a simulation.
Daily marks include the first move from initial capital. The gross comparison adds
actual costs back to the same fills. Funded reporting assumes a 5% annual INR cash
rate unless configured; intraday and self-financing (excluding interest) deduct zero.

`POST /api/analytics/tearsheet` accepts the DSL backtest selectors or an owned
`paper_session_id`. Optional fields: `annual_rate` (fraction), `rate_as_of`,
`financing`, `daily_icv` and `benchmark: "NIFTY 50"`. Signed-in reports return a
`run_id` for owner-only `GET /api/analytics/runs/<id>`. DSL responses also include
`analytics_v2`. See [daily metrics and assumptions](docs/superpowers/specs/2026-12-22-risk-tearsheets.md).

**Risk → Growth scenarios** compares Kelly, half Kelly, inverse-volatility
and handcrafted allocations. Paste chronological net excess returns as
fractions, one column per asset. A separate stress test compares historical
and resampled log growth for candidate weights. Only the training prefix
is fitted (default first 80%). These are hypothetical scenarios, not orders.
See [inputs, constraints and limitations](docs/superpowers/specs/2026-12-22-growth.md).

**Risk → Annual volatility target** uses expected net Sharpe or a saved
significance run. Copy a positive estimate into the Studio draft explicitly;
preview it before use. **Capital protection preview** shows a separately
funded strategy's floor, exposure and gap breaches. Daily single-symbol v2
simulations and paper sessions can also set `protection` in Studio, e.g.
`{"cppi":{"drawdown":0.2,"multiplier":3},"trail":{"x":4}}`.
See [stop timing and as-published India VIX inputs](docs/superpowers/specs/2026-12-22-protection.md).

**Risk → Pre-trade limits** sets versioned account limits and stricter
portfolio/session overrides. Research opts in with `risk_limits` on the
spec. Live requires explicit order notional (INR), daily order count,
drawdown fraction and maximum symbols. Inspect rejected orders in Paper
and Risk. See [projection and reservation rules](docs/superpowers/specs/2026-12-22-limits.md).

## Account reconciliation

Use **Ops → Reconcile** with a session ID. Paper replays the original
observations; live compares all strategies on the bound account against
broker cash, inventory and orders. **Compare decisions and fills** shows
differences from the recorded decision clock. A cancellation request is
not a settlement: check again for late fills.

Live requires a dedicated account with server-side `KITE_OWNER_ID` and
`KITE_ACCOUNT_ID` (or `ANGEL_OWNER_ID` and `ANGEL_ACCOUNT_ID`) in addition to
the existing authorization and risk gates. Missing or mismatched records
block dispatch. See [assumptions, audit and recovery](docs/superpowers/specs/2026-12-22-reconciliation.md).

## Daily plans

After the NSE close, **Ops → Daily plan** records the INR sizing steps for a
session. **Paper auto** advances one due paper bar from the previous session.
**Semi** reads today’s stepped paper decision or proposes a live ticket.
Approval stores the frozen quantity; it does not send an order. Holidays,
unknown calendars, stale closes, missing sessions and gap strategies are
skipped or blocked. Scheduled runs need durable Postgres, `CRON_SECRET` and
a forward feed. See [calendar, steps and storage](docs/superpowers/specs/2026-12-22-daily-plans.md).
Approved live tickets may execute only from 09:20–09:30 IST. See
[ticket execution](docs/superpowers/specs/2026-12-22-ticket-execution.md).
Live vol-target, stop-risk and single-name v2 stay off unless
`BROKER_LIVE_DYNAMIC=1`. See
[live dynamic sizing](docs/superpowers/specs/2026-12-22-live-dynamic-stops.md).

## Walk-forward research

Sign in and run **Research → Walk-forward v2** before testing the full history.
The last 20% is reserved. Each fold searches only its training bars, then starts
flat with warmed indicators. With the defaults (252 training bars, three tests)
use at least 353 bars when signed in. Leave the grid `{}` for a fixed Spec.
Anonymous runs explore the entire dataset without a claimable holdout.

The first successful selection freezes its last training winner and costs.
Revealing its holdout uses the one blind test. A prior full-history backtest
or explicit audited rerun marks the sample contaminated. See the
[partition, objective and trial rules](docs/superpowers/specs/2026-12-22-walk-forward.md).

**Research → Robustness** tests the current Spec on development data. `POST
/api/research/significance` reports a one-sided daily test and seeded moving-block
intervals, with optional `prices` and `entries` simulations. `POST
/api/research/sensitivity` fits one or two parameter axes and displays either a
selected rule or an equal-weight preview of neighboring rule directions. Neither
endpoint consumes the reserved holdout. See [null assumptions and selection
rules](docs/superpowers/specs/2026-12-22-robustness.md).

**Research → Pair Lab** tests one daily series (`POST /api/research/stationarity`)
or both directions of a pair (`POST /api/research/cointegration`). Enter the
response symbol first. The report identifies the latest uninterrupted matched
sample, excluded rows, lag, thresholds, half-life, Hurst and variance ratio.
Non-rejection does not prove a unit root. See the [Pair Lab assumptions and
examples](docs/superpowers/specs/2026-12-22-pair-lab.md).

For **Johansen**, supply 2–12 symbols and `method:"johansen"` to the same
cointegration endpoint. Compare full-sample rank with historical fits based
only on earlier bars. `POST /api/research/kalman` uses two symbols and shows
the pre-update innovation and hedge separately from the updated estimate.
Default normalization makes the signal invariant to price units. See
[hedge units and reference data](docs/superpowers/specs/2026-12-22-hedges.md).

To simulate **pairs and triplets**, use **Pair Lab → Save privately to
Library & load Studio**, or compile “Kalman pair INFY TCS” or “Johansen
log triplet TCS INFY RELIANCE”. Only the fitting policy is saved. Inspect
the leg order and daily unit risk in Studio before starting stepped paper.
See [spread sizing and execution](docs/superpowers/specs/2026-12-22-spreads.md)
for warm-up, expiry and hedge drift. No live or raw Kalman execution.

## Forecast calibration

In **Studio → Forecast calibration**, choose daily CSV or adjusted Yahoo
history and enter rules as JSON. `POST /api/forecast/scalar-estimate` shows
the latest raw and capped forecast, scalar, units, prior fit dates and any
blocked inputs. Automatic estimates pool at least 250 earlier observations.
This preview does not place orders or change a saved strategy. See
[forecast rules and units](docs/superpowers/specs/2026-12-22-forecast-calibration.md).

**Studio → Forecast weights & target** explains a static correlation
scenario via `POST /api/forecast/handcraft`. Add one forecast per row and
an account (INR, annual target and daily volatility as fractions) to see
the combined signal, whole shares, and proposed change before fees. See
[weights and sizing conventions](docs/superpowers/specs/2026-12-22-forecast-targets.md).

For **single-symbol simulation**, select daily history and use **Preview
& use forecast**. Try “EWMAC trend for RELIANCE” or “EWMAC trend and
breakout for INFY” in the compiler. The forecast and target charts use
`POST /api/forecast/preview`; the same v2 Spec runs in Studio backtests,
research and stepped paper. Forecast paper uses the daily history and
symbol selected in Studio. `fixed` capital is research-only; no forecast
strategy can place live orders. See [forecast replay and restart
semantics](docs/superpowers/specs/2026-12-22-forecast-replay.md).

In **Studio → Forecast calibration & replay**, load a mean-reversion template
or compile “linear mean reversion TCS”, “Bollinger mean reversion INFY” or
“cross-sectional mean reversion TCS INFY RELIANCE”. Preview edits, then
backtest or start paper. The basket requires independent daily prices, uses
one gross budget and rejects incomplete rebalances. Shorts are simulated
borrow only. See [signals and rounding](docs/superpowers/specs/2026-12-22-mean-reversion.md).

**Intraday replay:** load Buy on gap or Opening momentum in Studio, or
compile “opening gap momentum TCS INFY short”. The templates use adjusted
Yahoo 60-minute bars and simulated MIS. Preview to apply impact and deadline
edits. The signal observes the 09:15 IST open; simulated fills use a later
bar close. A missed exit leaves visible exposure and blocks entries. See
[session timing and costs](docs/superpowers/specs/2026-12-22-intraday-gaps.md).

**Research → Momentum scan** compares past and subsequent daily returns
across 49 horizon pairs (`POST /api/research/momentum-scan`). At least
the final 20% stays out of training. Compare rolling gross Sharpe proxies
with `/api/research/regime-report`. Neither report configures a trade.
For paper replay, load a Studio momentum template or compile “time series
momentum TCS lookback 250 hold 25” or “xs momentum top 1 skip 21 TCS INFY
RELIANCE”. The latter uses 25 overlapping daily tranches. See
[spacing, ranks and limitations](docs/superpowers/specs/2026-12-22-momentum.md).

**Seasonal hypotheses:** In Studio select January reversal, Same-month
momentum or experimental April reversal. Supply known exchange holidays
before preview or paper replay. Unlike the descriptive monthly calendar,
these simulations freeze ranks at a prior close, use simulated borrow and
charge actual model costs against the common account. Check sparse periods,
constituent history and the [dated return windows](docs/superpowers/specs/2026-12-22-seasonal.md).

## Portfolio weights

Use **Portfolio → Preview weights** with a forecast system and a list of
instruments. `POST /api/portfolios/preview-weights` accepts `symbols` or an
owned `watchlist_id`, `method` (`equal`, `handcrafted`, `bootstrap`), a
nonnegative integer `seed`, daily data selectors and a forecast Spec or
template. Review the correlation source, fit dates and solver diagnostics
before interpreting an allocation. This preview runs each symbol separately;
it does not trade. See [portfolio assumptions](docs/superpowers/specs/2026-12-22-portfolio-weights.md).

**Portfolio → Test current inputs** shares one cash balance across instruments.
For `POST /api/backtest/dsl` and authenticated `POST /api/paper/start`, use a
multi-symbol daily forecast Spec, or pass a forecast and `symbols` or an owned
`watchlist_id`. Use `portfolio: {"method":"equal","preset":"asset_allocator",
"holidays":["2025-04-18"]}` for weekly +10 reviews with known exchange holidays.
Review the dated targets, filled exposure, costs and warnings in the replay.
Portfolio execution is simulated only; fixed capital is research only.
See [execution and feasibility](docs/superpowers/specs/2026-12-22-portfolio-replay.md).

Sign in and **Refresh saved lists** to convert a watchlist or load a saved
portfolio. Edit instrument dates, groups and allocation, then save before
using **Backtest saved** or **Check feasibility**. Select a run and choose
**Recheck saved inputs** to reproduce it without fetching market data again.
Archived results include the original inputs, costs, holdings, dated weights,
warnings and tearsheet. Active paper references block deletion.
See [API and storage](docs/superpowers/specs/2026-12-22-saved-portfolios.md).

## Broker execution (paper → live)

Use Paper for simulated fills. Ops separates the after-close decision, approval and next-session checks. A direct session step cannot submit a protected ticket.

| Gate | Requirement |
|------|-------------|
| Default mode | `BROKER_EXECUTION_MODE=paper` (or unset) |
| Server kill-switch | `BROKER_LIVE_ENABLED=1` (re-checked at order submission) |
| Broker-account auth | `BROKER_LIVE_ALLOWED_USERS` must include the signed-in Studio user's numeric id |
| Credentials | Kite and/or Angel env vars (same as market data) |
| Session opt-in | `execution_mode=live` + JSON `confirm_live: true` on start |
| Market data | Live feed only — CSV / upload replay cannot drive real orders |
| Execution | Single-symbol long-only CNC. Default remains v1 `percent_equity`. `BROKER_LIVE_DYNAMIC=1` also allows vol-target, stop-risk and single-name v2, still cash-capped. |
| Persistence | PostgreSQL for live execution. SQLite is for research and paper practice. |
| Account | Dedicated broker identity matched to the numeric owner and instrument |
| Readiness | Journal reports evidence gaps at start. Strict policy rejects gaps at start, arming and dispatch. |
| Submission | Daily ticket, account controls, current verified costs, static egress, broker policy, open market, executable quote and order protection |

See [the operating guide](docs/operations.md) for the exact evidence and configuration contract.

Studio **Paper** view shows execution mode, broker, connection status, and a confirm checkbox for live. See `docs/superpowers/specs/2026-12-15-broker-paper-to-live.md`.

`fixed_shares` stays simulation-only. `volatility_target` and `risk_percent` stay simulation-only unless `BROKER_LIVE_DYNAMIC=1`. For daily ATR,
select the actual bar interval at CSV upload or supply a matching `timeframe` on replay.
Weekly/monthly bars and unspecified CSV cadence cannot provide daily ATR. Intraday sizing
uses only prior completed sessions. A positive percentage stop takes priority over ATR for
`risk_percent`. Paper can use live data without submitting orders. An acknowledgement
is not a fill: pending intents are reconciled before any new order, even after a restart.
**Stop disables trading; it does not cancel broker orders or liquidate holdings.** It
checks any outstanding order without fetching candles. If still pending, use **Reconcile
order** (repeat Stop or Step) to book later fills without resuming trading.
See [the integration contract](docs/superpowers/specs/2026-12-22-execution-gate.md).

## API highlights

| Endpoint | Purpose |
|----------|---------|
| `POST /api/auth/register` / `login` | Accounts + JWT |
| `POST /api/strategies/compile-nl` | NL → Spec |
| `GET /api/library` | Builtin + community + mine |
| `POST /api/backtest/dsl` | Backtest a Spec (CSV or live frame) |
| `POST /api/paper/start` + `/step` | Create a session, advance paper or reconcile a pending order |
| `GET/POST /api/journal` | Private event timeline and notes |
| `PUT/DELETE /api/journal/<id>` | Manage an owned note |
| `GET /api/journal/report?period=2026-Q4&format=html` | IST month or quarter export, JSON by default |
| `POST /api/journal/fit-questionnaire` | Record strategy fit without changing the active spec |
| `GET /api/journal/go-live-checklist?session_id=1` | Check current evidence. POST answers to save a review. |
| `GET /api/broker/status` | Live routing readiness (no secret values) |
| `GET /api/marketdata/providers` | Adapter readiness (no secret values) |
| `GET\|POST /api/marketdata/ohlcv` | Normalized India OHLCV |
| `POST /api/run-backtest` | Classic named strategies |
| `POST /api/research/optimize` | Parameter grid search |
| `POST /api/research/walk-forward` | Walk-forward validation |
| `POST /api/research/walk-forward-v2` | Train-only selection, stitched equity and holdout dates |
| `POST /api/research/holdout-test` | Test a frozen `holdout_id` once |
| `GET /api/research/trials` | Private trial history, newest first |
| `POST /api/research/compare` | Side-by-side strategy compare |
| `GET/POST /api/watchlists` | Multi-symbol watchlists |
| `POST /api/watchlists/<id>/run` | Independent simulations or explicitly shared CSV replay |
| `POST /api/library/<id>/fork` · `/like` | Marketplace fork & like |

## Tests

```bash
DATABASE_URL="sqlite:///$(mktemp)" python3 -B -m unittest discover -s tests
```

## Design

- Phase 1: `docs/superpowers/specs/2026-12-09-platform-phase1-design.md`
- Phase 2: `docs/superpowers/specs/2026-12-10-platform-phase2-design.md`
- Market data: `docs/superpowers/specs/2026-12-10-india-live-marketdata.md`
- Broker paper→live: `docs/superpowers/specs/2026-12-15-broker-paper-to-live.md`
