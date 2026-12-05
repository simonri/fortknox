# Accounted -> Fortknox port

Everything needed to port every feature of Accounted (the pinned tree `/home/simon/.cache/fortknox/accounted-f55bc8614`, see
[The pin](#the-pin)) onto this repo's stack without further input.

| File | What it is |
|---|---|
| [PLAN.md](PLAN.md) | Decisions, target architecture, cross-cutting designs, waves, verification, switch-on checklist. Start here. |
| [EXECUTOR.md](EXECUTOR.md) | The protocol every chunk executor follows. |
| [PIN](PIN) | The Accounted commits the port is pinned to (`head`) and was pinned to before (`base`). |
| [modules.toml](modules.toml) | The 36 target modules: wave, target packages, the Accounted paths and DB-name keywords they own. |
| [modules/](modules/) | Generated per-module briefs: size, chunks, dependencies, DB objects. |
| [manifest/](manifest/) | Generated coverage checklist: files, routes, pages, mcp_tools, crons, events, tests, db_objects, i18n, env, npm_deps, chunks, module_deps, stubs, and `delta.csv` (the rows of the last re-pin's delta and schema chunks). Statuses live in `manifest/status/<module>.csv`. |
| [schema/](schema/) | Snapshot of Accounted's final database at the pin (all 1,716 migrations replayed) plus function/trigger/policy catalogs; `schema/base/` holds the previous pin's catalogs. |
| [tools/inventory.py](tools/inventory.py) | Regenerates the manifest and briefs; `--check` fails on unmapped rows, `--require-done` on open rows (todo, delta, held); `--repin` moves the manifest to a new pin ([tools/repin.py](tools/repin.py)). |
| [tools/wave_args.py](tools/wave_args.py) | Prints the Workflow args for a wave (pending chunks only: schema, then delta, then todo). |
| [tools/schema_snapshot.sh](tools/schema_snapshot.sh) | Replays a pinned tree's migrations and writes the schema snapshot. |
| [workflows/](workflows/) | `wave0_foundation.js`, `port_wave.js`, `wave7_integration.js`. |
| [RESIDUALS.md](RESIDUALS.md) | Verifier findings left open on partial chunks of modules that landed. Wave 7 burns them down. |
| [RULINGS.md](RULINGS.md) | Binding answers to questions executors raised during execution. |
| [DECISIONS.md](DECISIONS.md), [FOLLOWUPS.md](FOLLOWUPS.md) | Logs written during execution. |

## Running it

Before the first run:

1. Merge the `port/plan` PR into master, then run `git pull` in `/home/simon/dev/fortknox` (master tracks `origin/master` on `simonri/fortknox`; the old Bessel remote is kept as `bessel`).
2. Check that the pinned tree `/home/simon/.cache/fortknox/accounted-f55bc8614` exists (recreate it as [The pin](#the-pin) says).
3. Raise "Dynamic workflow size" in `/config`. The default guideline is under 10 agents per workflow; the port needs roughly 600-900 agent runs in total.
4. Start Claude Code in `/home/simon/dev/fortknox`, then run:

```
Workflow({scriptPath: "/home/simon/dev/fortknox/docs/port/workflows/wave0_foundation.js"})
# then, for N in 1..6, with args = output of `python3 docs/port/tools/wave_args.py N --accounted ~/.cache/fortknox/accounted-f55bc8614`
Workflow({scriptPath: "/home/simon/dev/fortknox/docs/port/workflows/port_wave.js", args: {...}})
Workflow({scriptPath: "/home/simon/dev/fortknox/docs/port/workflows/wave7_integration.js"})
```

Each workflow stops cleanly if something does not land. Fix the cause, then re-run with `resumeFromRunId`,
or regenerate args, since completed chunks are skipped.

## Regenerating the manifest

```
python3 docs/port/tools/inventory.py --accounted /home/simon/.cache/fortknox/accounted-f55bc8614 --check
```

Always pass the pinned tree (RULINGS ruling 15). A regeneration never renumbers: every file with a `files.csv` row
keeps its chunk, so a chunk id keeps naming the same files.

## The pin

The manifest is generated from `erp-mafia/accounted@f55bc8614` (2026-11-29); it was at `b0b481b9d` before.
[PIN](PIN) holds both, and every tool takes its default trees from it. A pinned tree is a read-only `git archive`
extraction of the commit from the clone `~/.cache/fortknox/accounted-src` (which holds both commits and is only read,
for `git diff` between them). Recreate one with:

```
mkdir -p ~/.cache/fortknox/accounted-f55bc8614
git -C ~/.cache/fortknox/accounted-src archive f55bc8614 | tar -x -C ~/.cache/fortknox/accounted-f55bc8614
chmod -R a-w ~/.cache/fortknox/accounted-f55bc8614
```

Executors read only the pinned tree. Only the orchestrator moves the pin, between waves (RULINGS ruling 15).

## Re-pinning

1. Extract the new commit as above and set `base=` (the current head) and `head=` (the new commit) in [PIN](PIN).
2. Copy the current catalogs (`schema/*.psv`, `rpc_calls.txt`) to `schema/base/` and the current
   `accounted_public_schema.sql` outside the repo, then rebuild the snapshot from the new tree as
   [schema/README.md](schema/README.md) says (a replay failure is listed in `replay_failures.txt`).
3. Map new top-level paths in `modules.toml` until `inventory.py --check` reports `unmapped=0`.
4. Run `python3 docs/port/tools/inventory.py --accounted <new tree> --repin --base-schema-sql <old schema sql> --check`
   once ([tools/repin.py](tools/repin.py) says what it changes). It writes `repinned=` into PIN and refuses to run
   twice.
5. Run the delta waves: `wave_args.py 0` first prints only the `platform.schema.NN` chunks; land them, then run
   wave 0 again and waves 1-6 as usual. Each module runs its `<module>.delta.NN` chunks before its new todo chunks.
   Rows with status `held` would wait for the user and never be scheduled; since RULINGS 16 a re-pin holds none.
