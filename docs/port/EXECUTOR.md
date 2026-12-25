# Executor protocol (one chunk)

You are porting one chunk of Accounted into Fortknox. Read `docs/port/PLAN.md` sections 1 and 4 first; they
are binding. The Accounted source is the pinned tree `/home/simon/.cache/fortknox/accounted-f55bc8614` (docs/port/PIN
`head`; read-only: never edit it or run scripts in it). Never fetch, pull or check out Accounted anywhere (RULINGS
ruling 15).

## Inputs

- Chunk id, e.g. `invoicing.api.03`. Its files: rows of `docs/port/manifest/files.csv` with `chunk == <id>`.
  A delta or schema chunk (`invoicing.delta.01`, `platform.schema.01`) lists its rows in
  `docs/port/manifest/delta.csv` instead: follow "Delta chunks" or "Schema chunks" below.
- Its tests: rows of `docs/port/manifest/tests.csv` whose subject is in the chunk (`files.csv` rows with
  kind test and the same chunk id), plus pg tests mapped to the module.
- Related rows in `routes.csv`, `pages.csv`, `mcp_tools.csv`, `crons.csv`, `events.csv`, `db_objects.csv`
  whose `file`/`module` points into the chunk.
- Module brief: `docs/port/modules/<module>.md`.

## Steps

1. **Set up.** Your worktree is on branch `port/<module>`.
   - Run `git pull --ff-only`, so you have the previous chunk's work.
   - Run `scripts/worktree-setup.sh` if `.venv`/`node_modules` are missing.
2. **Read.** Read every source file in the chunk and the files they import that are not yet ported. Grep for `PortStub` and read `manifest/stubs.csv` to see what exists.
3. **Port the chunk by layer:**
   - **`api` layer** goes to `services/api/src/api/<target>/` (target packages are listed in `modules.toml`).
     - Business logic goes to `service.py` or a named submodule, queries to `repository.py`, and pydantic models to `schemas.py`.
     - Route handlers go to `endpoints.py`, keeping the HTTP method, the path (minus `/api`), status codes, the response JSON shape and the Swedish error messages.
     - Accounted's `withRouteContext` options (auth, MFA, scopes, roles, idempotency, rate limit) map to FastAPI dependencies from wave 0.
     - Cron routes become Dramatiq actors and replace the placeholder registered in wave 0. Event emits go through `api.events.bus`.
     - RPCs called by this code (`db_objects.csv` disposition `python_service`) are ported into the service. The `SET LOCAL` flags the SQL version set are applied via `sanctioned()`.
   - **`web` layer** goes to `apps/web/src/routes/...` (same URL) and `apps/web/src/components/<area>/`.
     - Copy JSX and Tailwind as they are.
     - Replace data access with `@fortknox/client` + TanStack Query, `next/*` with TanStack Router/Start equivalents, and `useTranslations` with use-intl (same keys).
     - Run `make clients` first if the API chunk added endpoints.
     - Some `src/lib` helpers are imported by components: formatters, client-side invoice math, label maps. Copy them into `apps/web/src/lib/<area>/` the first time a web chunk needs them, and record the extra target path in the file row's notes (`also web: <path>`).
   - **`script` layer** becomes a Typer command in `services/api/src/api/cli/` (or `scripts/*.py` for repo tooling).
   - **`package` layer** goes to `packages/<name>/`, with the base URL and branding changed to Fortknox. Wire identifiers stay unchanged (PLAN §1 decision 2).
   - **`tests` layer** (test files whose subject the generator could not locate): find what each file tests (grep the TS imports). Port the test next to that subject's Python or web port. If the subject is not ported yet, port it as `needs_stub` tests against a stub in its owner module.
   - **`knowledge` layer:** copy or adapt into `docs/` or `.claude/` as PLAN §5 dev_knowledge says.
4. **Port the tests.**
   - Every original test case gets a counterpart: same scenario, same expected values.
   - Use real Postgres (Bessel's fixtures) rather than Supabase mocks.
   - Accounting, tax, report and format outputs get a parity fixture under `services/api/src/api/tests/parity/<module>/`, recorded with `docs/port/tools/parity/run.mjs`.
   - Break the code each new test covers once, see it fail, then restore.
     A broken loop can eat all memory (it killed the machine on 2026-12-24): run every such pytest run under a limit, `(ulimit -d 2500000; FORTKNOX_ENV=testing uv run python -m pytest <file> -q)`, and never break a loop's exit condition so that it cannot end.
5. **Cross-module calls.** If you need code owned by another module that is not ported, add a `PortStub` and a row in `manifest/stubs/<your module>.csv` (PLAN §4.10). When you implement a stub your module owns, close it with a `stubs` row in your status file. Never port another module's code into yours. If the code is owned by your module but sits in a later chunk, port the needed function now and mark its row `done` with note `ported early by <chunk>`.
6. **Update the manifest.**
   - Never hand-edit the generated CSVs. Write statuses to `docs/port/manifest/status/<module>.csv` (columns `table,key,status,notes`, one file per module so parallel branches never conflict).
     - `table` is the CSV name without `.csv`, e.g. `files`, `routes`, `tests`, `db_objects`, `chunks` or `stubs`.
     - `key` is that CSV's first column.
   - Set `status` to `done`, `replaced` or `dropped`. For `notes`, give the target path, write `cases n/m` for tests, and give a one-line reason for dropped or replaced rows.
   - Rows you could not finish stay `todo` with a note.
   - Add a `chunks,<chunk id>,done` row only if all the chunk's file rows are closed.
   - A key already in some status file is updated in that file (platform.csv holds many modules' db_objects rows);
     add a row to your module's file only when no file holds the key. `--check` refuses a key in two files.
   - A row with status `delta` inside a todo chunk was ported early at the previous pin: bring that port to the
     pinned tree (as a delta chunk does) and close it with the chunk.
   - No row is `held` (RULINGS 16: every Accounted feature is ported, none waits for approval). Should a re-pin ever
     mark one, it is in no chunk and you leave it.
   - Then run `python3 docs/port/tools/inventory.py --accounted /home/simon/.cache/fortknox/accounted-f55bc8614 --check`,
     which merges the overlay into the CSVs, and commit both.
7. **Check.**
   - Run `scripts/check.sh` and fix until it is green.
   - Run `FORTKNOX_ENV=testing uv run python -m pytest src/api/tests/<module> -q -n auto` (from `services/api`) and fix until green.
   - For web changes, run `node_modules/.bin/tsc --noEmit` and vitest for the touched files.
8. **Commit and push.** Commit with message `port(<module>): <chunk id> <short summary>` and push `port/<module>`.
9. **Return** the structured result the workflow asks for: chunk, status, files closed/total, tests cases ported/original, new stubs, open issues.

## Delta chunks (`<module>.delta.NN`)

A re-pin (README "Re-pinning") moved the pin from `b0b481b9d` to `f55bc8614`. A delta chunk's rows are the rows of
`docs/port/manifest/delta.csv` with `chunk == <id>` (columns `table,key,module,change,added,removed,old_path`), not
files.csv rows. Each was done at the old pin, or is a new test of a closed chunk. The FOLLOWUPS entry "Accounted
re-pin" lists, per chunk, what changed upstream in invoicing, purchasing, salary and assets: use it as a head start.

1. For each `files` row, read the upstream change and the file at head:
   `git -C /home/simon/.cache/fortknox/accounted-src diff b0b481b9d f55bc8614 -- <path>` (for a rename, `-M` with the
   old path from `old_path` too) and `/home/simon/.cache/fortknox/accounted-f55bc8614/<path>`. The row's notes name the
   Fortknox target (after the `delta ...: +X/-Y;` prefix).
   - `modified` / `renamed`: update the existing Fortknox port and its tests so they match head: every changed
     function, branch, message, route and test case. A renamed file keeps its Fortknox location unless the move changes
     its owner module; then move it and record that in the notes.
   - `deleted`: remove the Fortknox port, or re-home it if a successor took over its code (check the head tree for a
     renamed or moved successor and its manifest row). Never delete a port that other code still imports without
     porting the replacement.
   - `new`: a test added upstream whose subject chunk is closed: port it next to the subject's port.
2. The routes, pages and tests rows keyed by the same file follow it: close them with the file.
3. `db_objects` rows (Python-ported functions such as `python_service`, policies): port the head definition into the
   owning service or tenancy test. `removed` rows: remove what Fortknox ported of them.
4. Other tables (`events`, `crons`, `mcp_tools`, `env`): `removed` means gone upstream; remove the Fortknox
   counterpart or record why it stays.
5. Close each row: status `done` (or `dropped` with a reason for something removed upstream), notes with the target and,
   for tests, `cases n/m`. Update the row in the status file that already holds it. Then write the
   `chunks,<module>.delta.NN,done` row.

## Schema chunks (`platform.schema.NN`)

These run first, in wave 0, before any module delta. Their rows are `delta.csv` rows with `table == db_objects`:
tables (columns, constraints, indexes, seeds), kept SQL functions (`sql_integrity`, `sql_keep`), new functions not yet
decided (`python_or_sql_review`) and triggers, each `new`, `modified` or `removed` upstream.

- The head definition is in `docs/port/schema/accounted_public_schema.sql` (and `accounted_seed_data.sql`); the
  migrations that changed it are the files in `/home/simon/.cache/fortknox/accounted-f55bc8614/supabase/migrations`
  that are not in `/home/simon/.cache/fortknox/accounted-b0b481b9d/supabase/migrations`. Fortknox's current version
  is in `services/api/migrations/` and the models and alembic_utils entities under `services/api/src/api/models/`.
- Write new Alembic revisions on master's single head, following the `/db-migration` skill. Never edit an existing
  revision. Rewrite `auth.*`, `request.jwt.*` and `gnubok.actor_*` as PLAN 4.1 step 3 says, and leave out RLS.
- A new table gets its model (and is `done` only with it: `tests/test_models.py` checks); a changed one gets its model
  updated. A seed change is a data revision.
- A new `python_or_sql_review` function is decided by the rule of PLAN 4.1 step 5, recorded as a
  `disposition=<d> <reason>` note. One that stays SQL is created here; one that moves to Python is closed with that
  note and ported by the chunk whose code calls it.
- Any change to a trigger or a kept function ships with an integrity test (`services/api/src/api/tests/integrity/`).
- An upstream change to an enforcement trigger (migration 017's, or a guard like retain_sie_batch_entry) is ported
  like any other kept function: a new revision with the head body, the usual app.* / sanctioned() rewrites, and an
  integrity test. The one founder-approved exception Accounted has made to them, the support removal of an undone SIE
  import (migration 20261120140000), is ported (revision 0013_support_sie_removal, RULINGS 16); no row is `held`.
- Close each row as above (rows the re-pin added sit in `status/platform.csv`), then the chunks row. Run
  `uv run task test` (from `services/api`), not just a module suite: a schema change can break any module.

## Deciding

You decide. There is no "awaiting user confirmation" state, and no row stays `todo` for sign-off.
- Read `RULINGS.md` first: its rulings are binding.
- When the plan doesn't settle a question, choose what best preserves Accounted's behavior, add a line to `DECISIONS.md`, close the row and continue.
- The only exception is a change to a PLAN §1 decision. Record it in `DECISIONS.md` as `NEEDS USER:` and port the rest of the chunk.

## Rules that bite

- Use Decimal for money, never float. Use `js_round2` where TS had `Math.round(x*100)/100`. Account numbers are strings.
- Only `api.bookkeeping.engine` writes journal tables. Never bypass integrity triggers, and never set a `gnubok.allow_*` flag outside the service that the SQL RPC it replaces used it in.
- Do not add dependencies beyond PLAN §3.3 and `npm_deps.csv` replacements without a `docs/port/DECISIONS.md` line.
- Do not touch another module's files except adding a stub, `make clients` output, or the shared registries (`api/api.py` router includes, `events/registry.py`, `worker` cron table, `stubs.csv`).
- Swedish domain logic is ported from the TS, never from memory. If the TS is ambiguous, load the matching `swedish-*` skill and port what the TS does.
- Keep each chunk's diff to the chunk. Write improvements you noticed to `docs/port/FOLLOWUPS.md`.
