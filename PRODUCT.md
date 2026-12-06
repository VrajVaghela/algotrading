# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

**Assumed from project docs + brief:** Quantitative traders and strategy researchers who need to configure a backtest, upload market CSV data, and read performance (returns, risk, trades) quickly on a desktop browser.

## Product Purpose

AlgoTrader is an algorithmic trading backtesting dashboard. Users upload historical market data, pick a strategy and parameters, run a backtest, and inspect equity, drawdown, metrics, and trade history — including a detailed candlestick analysis view.

Success means a trader can go from data → configured strategy → trustworthy results without leaving the dashboard.

## Positioning

A focused backtesting workbench with multiple built-in strategies (MA, RSI, MACD, Bollinger, VWAP, regime) and an interactive chart layer — not a brokerage, not a live trading terminal.

## Operating Context

- Primary surface: strategy configuration sidebar + results workspace (metrics, equity/drawdown charts, trade blotter)
- Secondary surface: interactive OHLC chart with indicator overlays and buy/sell markers (`chart.html`)
- Typical session: upload CSV → tune params → Run Backtest → scan metrics → open detailed graph
- Currency context: Indian markets (₹), IST-aware chart timestamps

## Capabilities and Constraints

- Stack (existing): static HTML/CSS/JS frontend + Flask API (`src/api_server.py`); Chart.js on dashboard, Lightweight Charts on detail page
- Strategies and form controls must remain functional; API contracts (`/api/run-backtest`, `/api/upload`) unchanged
- **Undecided:** auth, multi-user, live trading — out of scope

## Brand Commitments

- Product name: **AlgoTrader**
- User-pinned visual brief: professional **Bloomberg-style** density *or* modern **Vercel-style** clean UI — modern, clean, professional trading-tool feel
- Do not invent brokerage partnerships, performance guarantees, or live market claims

## Evidence on Hand

- Working frontend: `frontend/index.html`, `frontend/styles.css`, `frontend/app.js`, `frontend/chart.html`
- Backend + sample data under `src/`, `Equity_1min/`, `futures_1_day/`
- Project narrative: `PROJECT_DESCRIPTION.md`
- No brand logo assets beyond inline SVG; no customer testimonials

## Product Principles

1. Task first: configuration and results must be scannable under time pressure
2. Numbers earn trust: metrics, P&L signs, and tables stay precise and readable
3. Density without clutter: professional trading-desk information density, not decorative chrome
4. Preserve every working control and data path while replacing the visual system

## Accessibility & Inclusion

**Assumed:** keyboard-reachable forms, visible focus, sufficient contrast for dark UI; no confirmed WCAG target beyond that.
