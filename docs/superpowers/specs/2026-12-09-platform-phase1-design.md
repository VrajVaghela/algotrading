# AlgoTrading Platform — Phase 1 Design

**Date:** 2026-12-09  
**Status:** Approved for implementation  
**Audience:** Multi-user product  
**Market:** India-first, market-agnostic execution core  

## Goals

Ship a modular-monolith product where traders can:

1. Create accounts and own strategies
2. Describe strategies in natural language → compile to a safe Strategy DSL
3. Backtest DSL (and built-in) strategies on India historical OHLCV
4. Paper-trade the same DSL on a simulated live bar stream
5. Browse a curated + user strategy library

## Non-goals (Phase 1)

- Real-money brokerage / order routing  
- Team orgs / SSO  
- US market data as first-class  
- Unsandboxed arbitrary Python execution in production path  
- Paid marketplace  

## Architecture

Modular monolith (single deployable Flask app):

```
Web UI → API (auth | strategies | backtest | paper | marketdata)
           → SQLite/Postgres (SQLAlchemy)
           → Execution core (same engine for backtest & paper)
           → Market data adapters (CSV upload + bundled India samples)
```

Domains:

| Module | Responsibility |
|--------|----------------|
| `platform.db` | Persistence models & session |
| `platform.auth` | Register / login / JWT |
| `platform.dsl` | Strategy Spec schema + validation |
| `platform.nl` | NL → DSL compiler (rule + optional LLM) |
| `platform.dsl_strategy` | DSL → `BaseStrategy` signals |
| `platform.paper` | Paper account + bar-step simulation |
| `platform.library` | Built-in unique strategies catalog |
| Existing `backtest_engine` | Shared execution |

## Strategy DSL

Versioned JSON Spec:

- `universe` (symbols, timeframe)
- `indicators` (allowlisted types from `indicators.py`)
- `entry` / `exit` boolean expressions
- `sizing` + `constraints`

NL never executes. It compiles to Spec → user confirms → validate → save version.

Advanced path (Phase 1 stub): export Spec → Python `BaseStrategy` subclass text (execution remains DSL-only until sandbox lands in Phase 2).

## Paper trading

Phase 1 paper mode replays historical (or uploaded) bars as a delayed “live” stream:

- Same DSL strategy + commission/slippage model as backtest
- Session state: cash, position, fills, equity
- API: start / step / status / stop

This validates signal→order path without a live NSE feed. Live adapters are Phase 2/3.

## Auth & multi-user

- Email + password (werkzeug hashes)
- JWT bearer tokens
- Strategies, backtest runs, paper sessions scoped to `user_id`
- Public flag for library sharing

## Phased roadmap

1. **Phase 1 (this spec):** Auth, DSL, NL compiler, library, backtest, paper, dashboard  
2. **Phase 2:** Walk-forward, param search, risk controls, compare, richer marketplace  
3. **Phase 3:** Broker connect, Python sandbox, US markets, portfolios  

## Error handling

- Invalid DSL → 400 with field errors  
- NL parse failure → partial Spec + warnings, never silent wrong rules  
- Paper session missing → 404  
- Auth failure → 401  

## Testing

- DSL validation unit tests  
- NL → Spec golden cases  
- DSL strategy signal smoke test on sample bars  
- Auth register/login  
- Paper step produces equity updates  

## Tech choices

- Flask + SQLAlchemy + SQLite (default; `DATABASE_URL` for Postgres later)  
- JWT for API auth  
- Vanilla frontend evolved into multi-view SPA shell (auth, studio, library, backtest, paper)  
