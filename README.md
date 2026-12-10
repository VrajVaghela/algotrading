# AlgoTrader Studio

India-first algorithmic trading platform: describe strategies in natural language, compile them to a safe Strategy DSL, backtest on real OHLCV, and paper trade the same rules — on CSV replay or a live India market-data adapter.

## Features

- **Natural language → Strategy Spec (DSL)** with editable, validated rules
- **Unique strategy library** (curated + saved/community) with fork, like, and tag filters
- **Shared execution engine** for classic strategies, DSL backtests, and paper sessions
- **Auth** (register/login JWT) with per-user strategies, runs, and paper accounts
- **India market data adapters** — CSV replay, Yahoo (free/delayed), Zerodha Kite, Angel One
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

Open `http://localhost:5000`.

### Optional LLM refinement

Set `OPENAI_API_KEY` (or `LLM_API_KEY`) to refine NL→DSL via an OpenAI-compatible API. Without a key, the deterministic rule compiler still works.

```bash
export OPENAI_API_KEY=...
export JWT_SECRET=change-me
# optional Postgres later:
# export DATABASE_URL=postgresql+psycopg2://...
```

SQLite is used by default at `data/algotrading.db`.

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

See `.env.example` and `docs/superpowers/specs/2026-12-10-india-live-marketdata.md`.

## API highlights

| Endpoint | Purpose |
|----------|---------|
| `POST /api/auth/register` / `login` | Accounts + JWT |
| `POST /api/strategies/compile-nl` | NL → Spec |
| `GET /api/library` | Builtin + community + mine |
| `POST /api/backtest/dsl` | Backtest a Spec (CSV or live frame) |
| `POST /api/paper/start` + `/step` | Paper trading session |
| `GET /api/marketdata/providers` | Adapter readiness (no secret values) |
| `GET\|POST /api/marketdata/ohlcv` | Normalized India OHLCV |
| `POST /api/run-backtest` | Classic named strategies |
| `POST /api/research/optimize` | Parameter grid search |
| `POST /api/research/walk-forward` | Walk-forward validation |
| `POST /api/research/compare` | Side-by-side strategy compare |
| `GET/POST /api/watchlists` | Multi-symbol watchlists |
| `POST /api/library/<id>/fork` · `/like` | Marketplace fork & like |

## Tests

```bash
python3 -m unittest tests.test_platform tests.test_marketdata tests.test_phase2 -v
```

## Design

- Phase 1: `docs/superpowers/specs/2026-12-09-platform-phase1-design.md`
- Phase 2: `docs/superpowers/specs/2026-12-10-platform-phase2-design.md`
- Market data: `docs/superpowers/specs/2026-12-10-india-live-marketdata.md`
