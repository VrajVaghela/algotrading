---
version: 1
slug: "frontend-index-html"
primary_target: "frontend/index.html"
related_targets: ["frontend/styles.css","frontend/chart.html","frontend/app.js"]
---

# Surface: Backtesting Dashboard

## Scope & mode
Operate — full redesign of `frontend/index.html` (+ styles, chart page). Seed key: `28c17398`.

## Audience / task
Quant traders configure strategies, upload CSV, run backtests, and scan metrics/trades under time pressure.

## Direction contract

THESIS: Backtest results as a concourse departure board — cascading digit flips when a run lands, amber for drawdown stress, dense ruled rows for every trade; refuses floating glass metric cards and purple-gradient chrome.

OWN-WORLD: Matte black `#0D0D0D` ground, off-white flap type `#F5F5F0`, amber delay `#F5A623`, cancel red `#E23B3B`, on-time green `#2ECC71`; Barlow Condensed for board headlines and KPI cascade; tabular mono for prices; hairline row rules. World lends type, palette, density, and cascade only — standard web controls stay web controls.

STORY: Configure on the left rail → Run Backtest → watch KPIs cascade into place → read equity plate and blotter like a live departure board → open detailed graph.

FIRST VIEWPORT: Sticky board header (AlgoTrader wordmark + feed status). Left: strategy config rail with upload and Run. Right workspace: KPI cascade strip (Return, Sharpe, Drawdown, Win Rate, Trades, PF) → equity/drawdown charts → trade departure table. Primary action sits at the bottom of the config rail.

FORM: Split-Flap Concourse (winning challenger over assigned Cyanotype Blueprint), seed `28c17398`. Brief-pinned Bloomberg density honored via this world; Vercel Clean kept as the unused pick.

FINISH: unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict, DESIGN.md, and every shipping raster carrying its provenance

## Signature interaction
On backtest complete, KPI numerals cascade digit-by-digit (split-flap style) into final values; trade rows restyle with status colour without leaving the grid.

## Constraints
Preserve all form fields, API calls, Chart.js equity/drawdown, Lightweight Charts detail page, and working upload/run flows.
