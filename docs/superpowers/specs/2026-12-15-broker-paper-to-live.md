# Broker paper → live (Zerodha / Angel One)

**Date:** 2026-12-15  
**Status:** Implementation  

## Goals

1. Reuse Strategy DSL + paper session stepping for **live** India equity orders  
2. Support **Zerodha Kite** and **Angel One** order placement  
3. Keep **paper as the safe default** — live needs explicit opt-in at server + session  
4. Credentials only via environment variables (never hardcoded)  
5. Studio UI shows execution mode (paper vs live) and broker connection status  

## Non-goals

- Websocket tick streaming / order book  
- Automatic EOD flatten for live positions  
- Short selling / F&O product routing beyond CNC/MIS mapping  
- Republishing the live Studio app without an explicit user ask  

## Safety model

| Layer | Gate |
|-------|------|
| Default | `execution_mode=paper` — simulated fills, no broker HTTP |
| Server | `BROKER_LIVE_ENABLED=1` required for any live session |
| Credentials | Kite or Angel env vars present |
| Session | `execution_mode=live` **and** `confirm_live=true` on `POST /api/paper/start` |

Reject live starts with a clear error if any gate fails.

## Architecture

```
platform/broker/
  base.py       OrderRequest / OrderResult / BrokerAdapter
  kite.py       Kite Connect POST /orders/regular
  angel.py      Angel SmartAPI placeOrder (+ login)
  factory.py    choose_broker, live_enabled, require_live_allowed
  service.py    broker_status, place_market_order, whole-share qty
```

Paper sessions store `execution_mode`, `broker`, and `broker_product` on `meta_json`.  
On each live step, signal → whole-share quantity → market order → local cash/position update.  
Broker reject/error stops the session (`status=stopped`) and records `BROKER_REJECT` / `BROKER_ERROR` fills.

## APIs

| Endpoint | Purpose |
|----------|---------|
| `GET /api/broker/status` | Readiness (no secret values); `?probe=1` optional health |
| `POST /api/paper/start` | Accepts `execution_mode`, `confirm_live`, `broker` |
| `POST /api/paper/<id>/step` | Places live orders when session meta is live |

## Configure

```bash
# Still paper by default
export BROKER_EXECUTION_MODE=paper

# Allow live (kill-switch)
export BROKER_LIVE_ENABLED=1
export BROKER_PROVIDER=auto   # or kite | angel

# Zerodha
export KITE_API_KEY=...
export KITE_ACCESS_TOKEN=...

# and/or Angel One
export ANGEL_API_KEY=...
export ANGEL_CLIENT_CODE=...
export ANGEL_PASSWORD=...
export ANGEL_TOTP_SECRET=...
# or ANGEL_JWT_TOKEN=...
```

Market-data env (`MARKET_DATA_*`, Kite/Angel keys) continues to drive the OHLCV feed independently of execution mode.

## UI

Paper view: Execution mode, Broker, Confirm live checkbox, status strip, live warning copy.
