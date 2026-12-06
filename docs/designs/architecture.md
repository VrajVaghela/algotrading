# AlgoTrading architecture

- **Status**: Current (bootstrap baseline from existing codebase)
- **Date**: 2026-12-06
- **Source**: `PROJECT_DESCRIPTION.md` and `src/`

## Overview

AlgoTrading is an event-driven backtesting platform with a Flask REST API and a
vanilla JS dashboard. Traders configure strategies, run simulations on OHLCV
data (CSV/Excel/ZIP), and inspect metrics and charts.

## Target scope & file boundary

In scope for this baseline document:

- `src/backtest_engine.py` — simulation loop, positions, trades, costs
- `src/strategy.py` — pluggable strategies (`BaseStrategy`)
- `src/indicators.py` — technical indicators
- `src/performance.py` — risk and trade metrics
- `src/data_loader.py` — data ingest and column normalization
- `src/api_server.py` — HTTP API and static frontend serving
- `frontend/` — dashboard UI
- `main.py` — CLI (`serve`, `backtest`)

Out of scope (future designs): live trading, multi-asset portfolios, walk-forward
optimization, ML strategies, real-time market data feeds.

## Components

### Backtest engine

Bar-by-bar simulation with position sizing, commission, and slippage. Emits
`BacktestResult` (equity curve, trades, final capital).

### Strategies

Factory `get_strategy()` builds named strategies (MA crossover, RSI, MACD,
Bollinger, VWAP, and combinations). Each implements `generate_signals(df)`.

### API

- `GET /` — dashboard
- `GET /api/health`
- `POST /api/upload`
- `POST /api/run-backtest`
- `GET /api/strategies`
- `GET /api/data-info`

### Frontend

Single-page UI: strategy params, upload, metric cards, Chart.js equity/drawdown,
trade table.

## Invariants

1. Signals use only past bars (no look-ahead).
2. Required OHLCV columns after load: `date`, `open`, `high`, `low`, `close`, `volume`.
3. Costs (commission/slippage) are applied when opening/closing positions.
4. Strategy selection is by name string through the shared factory.

## Side effects

- Uploads write under `uploads/`.
- CLI/backtest runs may write `*_results.txt` / `*_out.txt` in the working directory.
- API caches loaded data in process memory for subsequent backtests.

## Implementation notes

Prefer extending `BaseStrategy` and the API strategy registry together. Keep
indicator math in `indicators.py`. New dashboard charts should consume the
existing `/api/run-backtest` JSON shape unless a design explicitly changes it.

## Open questions

- Parameter optimization / walk-forward flows
- Multi-symbol portfolios
- Persistence of run history beyond the current session
