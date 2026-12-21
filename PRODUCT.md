# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

<!-- inferred: init decision page unanswered; from Phase 1 README + design spec + user redesign brief -->
Primary users are India-first retail and independent quant traders who iterate on strategy ideas at a desk (often after market hours). Their job is to turn a trading idea into something they can test, compare, and paper-run before risking capital.

## Product Purpose

<!-- inferred -->
AlgoTrader Studio lets traders describe a strategy in natural language, compile it to a safe Strategy Spec (DSL), backtest on India OHLCV, browse curated and community strategies, and paper-trade the same rules on a shared execution engine — with optional live broker orders (Zerodha/Angel) only after explicit server and session opt-in. Success means a trader can go from idea → validated Spec → evidence → paper session without leaving the app or writing unsafe code.

## Positioning

<!-- inferred -->
The meaningfully different mechanism is **NL → editable, allowlisted Strategy Spec → same engine for backtest and paper**. Competitors may offer charting, Python notebooks, or black-box “AI strategies”; this product keeps the rules inspectable, India-first by default, and execution-consistent across Studio, Classic, and Paper.

## Operating Context

<!-- inferred -->
Frequent sessions: draft NL, compile, inspect Spec/warnings, backtest, skim metrics/equity/trades, save or share, step a paper session. Secondary: Classic named strategies with CSV upload; Library browse/load; auth for ownership of strategies, runs, and paper accounts. Light is typically desk lighting / evening screens — long Operate sessions, not a marketing glance.

## Capabilities and Constraints

Confirmed in Phase 1:

- Auth: email/password + JWT; guest can explore; sign-in required for save/paper ownership paths
- Views: Strategy Studio, Library, Classic Backtest, Paper Trading
- NL compiler (rule-based; optional LLM refine) never executes — Spec is the contract
- DSL validation; Classic backtest API preserved
- Paper mode steps historical bars as simulated live feed
- Stack: Flask modular monolith + vanilla HTML/CSS/JS SPA shell + Chart.js
- Optional live broker routing (Kite/Angel) behind `BROKER_LIVE_ENABLED` + session confirm; paper remains default
- Non-goals: SSO, arbitrary unsandboxed Python in prod path, paid marketplace, F&O/short-first live routing

Undecided: formal accessibility standard beyond sensible defaults; final production brand lock beyond “AlgoTrader Studio”.

## Brand Commitments

<!-- inferred from shipping product copy -->
Product name: **AlgoTrader Studio**. Voice is direct, technical, India-aware (₹, BANKNIFTY/NIFTY-style examples). No separate logo asset beyond the in-app brand mark.

## Evidence on Hand

- Live Phase 1 UI: `frontend/index.html`, `frontend/styles.css`, `frontend/app.js`
- Spec: `docs/superpowers/specs/2026-12-09-platform-phase1-design.md`
- README feature list and API table
- Bundled India sample data under `Equity_1min/`, `futures_1_day/`
- Do not fabricate testimonials, customer logos, or performance claims beyond what the local engine / configured broker produces

## Product Principles

1. **Inspectable rules over magic** — Spec and warnings stay visible; never hide the contract behind AI chat chrome.
2. **One execution truth** — Backtest and paper must feel like the same machine with different clocks.
3. **India-first specificity** — Symbols, currency, and sample language should feel local without locking the core.
4. **Operate for scan speed** — Dense work sessions need clear hierarchy, calm surfaces, and fast mode switching — not marketing clutter.
5. **Preserve function while replacing look** — Redesign may replace visual world; workflows and capabilities stay.

## Accessibility & Inclusion

<!-- inferred default; no product-specific WCAG mandate stated -->
Keyboard-reachable controls, visible focus, readable contrast for long sessions, and form labels on auth/studio inputs. No confirmed assistive-tech research yet.
