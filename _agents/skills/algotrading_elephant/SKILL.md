---
name: algotrading-elephant
description: Load AlgoTrading project context before EGM brainstorm, draft, or review.
---

# AlgoTrading elephant context

Use this skill at the start of EGM brainstorming or drafting for this repo.

## Read first

1. `PROJECT_DESCRIPTION.md` — product and module overview
2. `docs/designs/SITEMAP.md` — approved design index
3. `docs/designs/architecture.md` — baseline architecture
4. `AGENTS.md` — EGM artifact paths and workflow rules

## Code map

| Path | Role |
| --- | --- |
| `src/backtest_engine.py` | Event-driven backtest loop |
| `src/strategy.py` | Strategies + factory |
| `src/indicators.py` | TA indicators |
| `src/performance.py` | Metrics |
| `src/data_loader.py` | CSV/Excel/ZIP ingest |
| `src/api_server.py` | Flask API |
| `frontend/` | Dashboard |
| `main.py` | CLI entry |

## Constraints to carry into designs

- Prefer realistic costs (commission + slippage) in any simulation change.
- Preserve OHLCV column contracts after `DataLoader` normalization.
- Extend strategies via `BaseStrategy`; register names for API/CLI together.
- Keep approved specs in `docs/designs/`; scratch work in `.dev/docs/`.
