# Agent guidelines — AlgoTrading

This repository uses Google's **Elephant-Goldfish Model (EGM)** for
spec-driven design before non-trivial feature work.

EGM artifact directory: .dev/docs

## EGM setup

Install the Cursor local plugin (once per machine):

```sh
./scripts/setup-egm.sh
```

Then tell the agent:

```text
EGM_ROOT: ~/.cursor/plugins/local/egm
Read ~/.cursor/plugins/local/egm/docs/cursor.md.
```

Cursor support is experimental; see [EGM Cursor docs](https://github.com/google/elephant-goldfish-model/blob/main/docs/cursor.md).

## When to use EGM

| Situation | Skill |
| --- | --- |
| New feature or architectural change | `/egm-brainstorm` → `/egm-draft` → `/egm-review` |
| Small bug fix or minor patch | Fix directly, or `/egm-lite` |
| Map an existing tree with README contracts | `/egm-bootstrap <path>` |
| Spec may be out of date vs code | `/egm-drift-report docs/designs/` |

Commit **approved** specifications under `docs/designs/`. Keep scratch briefs,
drafts, and review reports in `.dev/docs/` (gitignored).

Do not invent a design doc for a trivial bug fix. Prefer updating an existing
design when the change affects a documented contract.

## Project context

- **Stack**: Python + Flask backtesting API; vanilla JS dashboard in `frontend/`
- **Core modules**: `src/backtest_engine.py`, `src/strategy.py`, `src/indicators.py`,
  `src/performance.py`, `src/data_loader.py`, `src/api_server.py`
- **Entry**: `main.py` (`serve` / `backtest`)
- **Overview**: `PROJECT_DESCRIPTION.md`
- **Elephant skill**: `_agents/skills/algotrading_elephant/SKILL.md`

Load the elephant skill (or `PROJECT_DESCRIPTION.md`) before brainstorming or
drafting so designs stay grounded in the real architecture.
