# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

<!-- inferred: init decision page unanswered; from Phase 1 README + design spec + user redesign brief -->
Primary users are India-first retail and independent quant traders who iterate on strategy ideas at a desk (often after market hours). Their job is to turn a trading idea into something they can test, compare, and paper-run before risking capital.

## Product Purpose

AlgoTrader Studio connects strategy research, simulation, portfolio risk and daily operating records for Indian markets. The editable strategy and the evidence behind each decision stay inspectable. Success means an owner can reproduce a test, trace a decision to a simulated fill or rejection and explain why a session is eligible or blocked.

## Operating Context

The nine workspaces support after-hours research and regular review. A guest can explore simulations. Signing in adds private strategies, saved trials, paper accounts, operating history and notes.

| Workspace | Main decisions |
|---|---|
| Studio and Library | Compile a strategy into validated rules, inspect its assumptions and save a version |
| Classic | Compare established strategies against a CSV history |
| Research | Select on development data, inspect sensitivity and significance, then open a frozen holdout |
| Portfolio | Model multiple instruments with shared cash and constrained weights |
| Risk | Inspect returns, drawdowns, volatility bands, protection and limits |
| Paper | Replay history or record forward practice with an independent simulated ledger |
| Ops | Compare decisions with fills, reconcile balances, review daily plans and ticket outcomes |
| Journal | Review strategy fit, annotate decisions, check evidence and export an IST month or quarter |

## Capabilities and Constraints

The rule compiler and optional language model produce data for validation. Arbitrary Python does not run as a strategy. Research and paper execution share decision logic. A new strategy version, another user's evidence or a replayed history cannot substitute for matching forward practice. Automatic diary events are immutable through the application. Only owners can edit their own notes.

Portfolio and intraday experiments remain simulations. The execution boundary covers authorized long-only single-instrument delivery tickets. Adapter support for positive market-open verification is still required before real dispatch. The [operating guide](docs/operations.md) explains the independent controls, default-off capabilities and failure recovery.

## Design principles

Keep the rules, warnings, currency and data source visible. Show paper and live records separately. Label quantities, simulation assumptions and unavailable values. Use a dark, high-contrast workspace with keyboard access, visible focus and labelled fields. Convey risk and readiness with text as well as colour.

## Project references

- The Flask application serves the mirrored interface from `public/`. Edit `frontend/` and synchronize every shipped file.
- The [README](README.md) covers the runtime, data, API and test commands.
- A clean checkout uses synthetic sample data when historical files are absent. Label simulation results as such.
