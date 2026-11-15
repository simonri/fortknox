# Executor protocol (one chunk)

You are porting one chunk of Accounted into Fortknox. Read `docs/port/PLAN.md` sections 1 and 4 first; they
are binding. The Accounted source is at `/home/simon/.cache/fortknox/accounted-src` (read-only: never edit, commit or run
scripts against its `.env.local`).

## Inputs

- Chunk id, e.g. `invoicing.api.03`. Its files: rows of `docs/port/manifest/files.csv` with `chunk == <id>`.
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
5. **Cross-module calls.** If you need code owned by another module that is not ported, add a `PortStub` and a row in `manifest/stubs/<your module>.csv` (PLAN §4.10). When you implement a stub your module owns, close it with a `stubs` row in your status file. Never port another module's code into yours. If the code is owned by your module but sits in a later chunk, port the needed function now and mark its row `done` with note `ported early by <chunk>`.
6. **Update the manifest.**
   - Never hand-edit the generated CSVs. Write statuses to `docs/port/manifest/status/<module>.csv` (columns `table,key,status,notes`, one file per module so parallel branches never conflict).
     - `table` is the CSV name without `.csv`, e.g. `files`, `routes`, `tests`, `db_objects`, `chunks` or `stubs`.
     - `key` is that CSV's first column.
   - Set `status` to `done`, `replaced` or `dropped`. For `notes`, give the target path, write `cases n/m` for tests, and give a one-line reason for dropped or replaced rows.
   - Rows you could not finish stay `todo` with a note.
   - Add a `chunks,<chunk id>,done` row only if all the chunk's file rows are closed.
   - Then run `python3 docs/port/tools/inventory.py --check`, which merges the overlay into the CSVs, and commit both.
7. **Check.**
   - Run `scripts/check.sh` and fix until it is green.
   - Run `FORTKNOX_ENV=testing uv run python -m pytest src/api/tests/<module> -q -n auto` (from `services/api`) and fix until green.
   - For web changes, run `node_modules/.bin/tsc --noEmit` and vitest for the touched files.
8. **Commit and push.** Commit with message `port(<module>): <chunk id> <short summary>` and push `port/<module>`.
9. **Return** the structured result the workflow asks for: chunk, status, files closed/total, tests cases ported/original, new stubs, open issues.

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
