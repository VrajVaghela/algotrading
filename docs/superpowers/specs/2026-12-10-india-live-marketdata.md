# India Live Market-Data Adapter

**Date:** 2026-12-10  
**Status:** Implemented (stacked on Phase 1)  
**Market:** India-first (NSE/BSE equities + major indices)

## Goal

Let paper trading (and DSL backtests) switch from CSV/upload historical replay to a real India market-data feed without hardcoding secrets.

## Approach

Modular adapters behind a shared contract in `src/platform/marketdata/`:

| Provider | When | Auth |
|----------|------|------|
| `csv` | Default / Phase 1 behavior | None |
| `yahoo` | Free/delayed India feed (practical default for `live` without broker keys) | None |
| `kite` | Zerodha Kite Connect | `KITE_API_KEY` + `KITE_ACCESS_TOKEN` |
| `angel` | Angel One SmartAPI | `ANGEL_API_KEY` + client login / JWT |

Selection:

1. Request body (`data_source`, `provider`, `symbol`, …)
2. Else `MARKET_DATA_*` env vars
3. Else CSV replay (preserves Phase 1)

Paper sessions store resolved market meta on `paper_sessions.meta_json`. Live sessions refresh OHLCV on each step and stay `active` while waiting for new bars instead of auto-completing.

## Non-goals

- Order routing / live brokerage execution
- Tick-level websockets (can be added later behind the same adapter interface)
- Merging Phase 1 PR — this work stacks on the Phase 1 branch

## Configure

See repo-root `.env.example` and README “Market data” section.

## API

- `GET /api/marketdata/providers` — readiness without exposing secrets
- `GET|POST /api/marketdata/ohlcv` — fetch normalized bars
- `POST /api/paper/start` and `POST /api/backtest/dsl` accept `data_source`, `provider`, `symbol`, `timeframe`, `lookback`
