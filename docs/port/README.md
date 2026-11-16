# Accounted -> Fortknox port

Everything needed to port every feature of Accounted (`/home/simon/.cache/fortknox/accounted-src`) onto this repo's stack
without further input.

| File | What it is |
|---|---|
| [PLAN.md](PLAN.md) | Decisions, target architecture, cross-cutting designs, waves, verification, switch-on checklist. Start here. |
| [EXECUTOR.md](EXECUTOR.md) | The protocol every chunk executor follows. |
| [modules.toml](modules.toml) | The 35 target modules: wave, target packages, the Accounted paths and DB-name keywords they own. |
| [modules/](modules/) | Generated per-module briefs: size, chunks, dependencies, DB objects. |
| [manifest/](manifest/) | Generated coverage checklist: files, routes, pages, mcp_tools, crons, events, tests, db_objects, i18n, env, npm_deps, chunks, module_deps, stubs. Statuses live in `manifest/status/<module>.csv`. |
| [schema/](schema/) | Snapshot of Accounted's final database (all 1,088 migrations replayed) plus function/trigger/policy catalogs. |
| [tools/inventory.py](tools/inventory.py) | Regenerates the manifest and briefs; `--check` fails on unmapped rows, `--require-done` on open rows. |
| [tools/wave_args.py](tools/wave_args.py) | Prints the Workflow args for a wave (pending chunks only). |
| [workflows/](workflows/) | `wave0_foundation.js`, `port_wave.js`, `wave7_integration.js`. |
| [RESIDUALS.md](RESIDUALS.md) | Verifier findings left open on partial chunks of modules that landed. Wave 7 burns them down. |
| [RULINGS.md](RULINGS.md) | Binding answers to questions executors raised during execution. |
| [DECISIONS.md](DECISIONS.md), [FOLLOWUPS.md](FOLLOWUPS.md) | Logs written during execution. |

## Running it

Before the first run:

1. Merge the `port/plan` PR into master, then run `git pull` in `/home/simon/dev/fortknox` (master tracks `origin/master` on `simonri/fortknox`; the old Bessel remote is kept as `bessel`).
2. Check that `/home/simon/.cache/fortknox/accounted-src` exists. If it doesn't, recreate it with `rsync -a --exclude '.env*' --exclude node_modules /home/simon/dev/accounted/ ~/.cache/fortknox/accounted-src/` and check that it is at `b0b481b9d`.
3. Raise "Dynamic workflow size" in `/config`. The default guideline is under 10 agents per workflow; the port needs roughly 600-900 agent runs in total.
4. Start Claude Code in `/home/simon/dev/fortknox`, then run:

```
Workflow({scriptPath: "/home/simon/dev/fortknox/docs/port/workflows/wave0_foundation.js"})
# then, for N in 1..6, with args = output of `python3 docs/port/tools/wave_args.py N`
Workflow({scriptPath: "/home/simon/dev/fortknox/docs/port/workflows/port_wave.js", args: {...}})
Workflow({scriptPath: "/home/simon/dev/fortknox/docs/port/workflows/wave7_integration.js"})
```

Each workflow stops cleanly if something does not land. Fix the cause, then re-run with `resumeFromRunId`,
or regenerate args, since completed chunks are skipped.

## Regenerating the manifest

```
python3 docs/port/tools/inventory.py --accounted /home/simon/.cache/fortknox/accounted-src --check
```

The Accounted checkout this plan was generated from is `erp-mafia/accounted@b0b481b9d`. Pin it; don't pull it
mid-port.
