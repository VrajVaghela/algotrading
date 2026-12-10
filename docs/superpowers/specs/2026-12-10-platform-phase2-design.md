# AlgoTrading Platform — Phase 2 Design

**Date:** 2026-12-10  
**Status:** Implementation (scope locked in Phase 1 roadmap)  
**Depends on:** Phase 1 modular monolith  

## Goals

1. **Risk controls** — stop-loss, take-profit, position sizing, max-drawdown kill-switch shared by backtest & paper  
2. **Parameter search** — grid search over Spec indicator params with ranked results  
3. **Walk-forward validation** — rolling/anchored in-sample → out-of-sample windows  
4. **Strategy compare** — side-by-side metrics for multiple Specs / builtins  
5. **Watchlists** — multi-symbol lists; run a Spec across symbols  
6. **Richer library** — fork/clone, tag filters, like counts  

## Non-goals

- Live broker / real orders (Phase 3)  
- Full Bayesian / genetic optimization  
- Cross-user billing for marketplace  

## Architecture additions

```
platform/
  risk.py          RiskConfig + apply in BacktestEngine
  optimize.py      grid search + walk-forward
  compare.py       multi-strategy metrics table
  watchlist.py     CRUD + multi-symbol runs
```

DSL `constraints` / `sizing` extended:

```json
"sizing": { "mode": "percent_equity|risk_percent|fixed_shares", "value": 95 },
"constraints": {
  "allow_short": false,
  "stop_loss_pct": 1.5,
  "take_profit_pct": 3.0,
  "max_drawdown_pct": 20
}
```

Engine applies stop/TP on open positions each bar; if drawdown from peak ≥ max, flatten and halt new entries.

## APIs

| Endpoint | Purpose |
|----------|---------|
| `POST /api/research/optimize` | Grid search |
| `POST /api/research/walk-forward` | Walk-forward report |
| `POST /api/research/compare` | Compare Specs |
| `GET/POST /api/watchlists` | List / create |
| `POST /api/watchlists/<id>/run` | Backtest Spec on each symbol |
| `POST /api/library/<id>/fork` | Clone builtin/public into mine |
| `POST /api/library/<id>/like` | Increment likes |

## UI

New **Research** view: optimize, walk-forward, compare. Library gains Fork / Like. Watchlists panel under Research.

## Testing

- Risk kill-switch flattens when DD breached  
- Grid search returns ranked candidates  
- Walk-forward produces ≥1 OOS window  
- Compare returns N metric rows  
- Watchlist CRUD + multi-run smoke  
