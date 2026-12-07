# CLAUDE.md

## Overview

Fortknox is Swedish bookkeeping software: a multi-tenant port of Accounted (`/home/simon/.cache/fortknox/accounted-src`, read-only) onto this stack. The port follows `docs/port/PLAN.md`; `docs/port/EXECUTOR.md` is the protocol for each chunk of it. Monorepo with:

- **Backend**: Python/FastAPI API server with PostgreSQL (pgvector), Redis
- **Frontend**: Vite+ / TanStack Start SPA with TypeScript
- **Workers**: Dramatiq background jobs, APScheduler crons

The product is double-entry bookkeeping under Swedish accounting law (Bokföringslagen) for sole traders (enskild firma) and limited companies (aktiebolag). Multi-tenant: users belong to companies via `company_members`; `teams` group companies for consultants. All code, comments, and commits in English.

## Hard Rules

The accounting rules are Swedish law, enforced by DB triggers. Code that violates them fails at runtime; code that works around the triggers breaks legal compliance. Never do either. (Accounted's hard rules 1-7, carried verbatim with Fortknox paths, `docs/port/PLAN.md` §1 decision 6.)

1. **Never edit or delete a posted journal entry outside the two sanctioned rättelse paths.** BFL 5 kap 5 § allows two correction tracks: (a) storno: cancel with `reverse_entry()`, correct with `correct_entry()` (`api.bookkeeping.engine`, the port of Accounted's `storno-service.ts`); (b) inline rättelse (founder-approved 2026-07-23): `correct_entry_metadata` / `correct_entry_lines_inline` (ported from the RPCs of the same name), which strike-and-replace inside the same verifikat with an immutable who/when log (`journal_entry_rattelse_log`), only in open unlocked periods. Past a lock, close or lock date, storno is the only path. A filed VAT or AGI declaration freezes nothing: both paths stay open while the period does, and the VAT page shows every change to a filed period (the `vat` module's port of Accounted's `src/lib/vat/filed-period-changes.ts`) so the declaration gets corrected. Never write to posted entries or their lines through any other route; never delete. The one sanctioned exception is Accounted's founder-approved support removal of an undone SIE import (2026-11-20, ported on the user's approval 2026-12-05, `docs/port/RULINGS.md` 16): `api.bookkeeping.engine.support_remove_undone_sie_import` (run by support through `api.cli bookkeeping support-remove-undone-sie-import`, dry run by default) deletes an undone import's reversed verifikat and their stornos when they net to zero and nothing references them, and renumbers the replacement import to its old-system numbers, logging everything to `audit_log`. Nothing else may use its flags.
2. **All journal writes go through `api.bookkeeping.engine`** (`services/api/src/api/bookkeeping/engine.py`). Never insert into journal tables directly: voucher numbers are assigned atomically by `commit_entry` (the port of the `commit_journal_entry` RPC) and must stay sequential, and gaps require documented explanations (BFNAR 2013:2, `voucher_gap_explanations`).
3. **Every entry balances**: `sum(debits) == sum(credits)`, both `> 0`.
4. **Respect period locks.** DB triggers block writes to closed/locked periods and behind the company lock date. Don't work around them: fix the flow that tried to write there. The only exception is that same support removal, which may renumber the replacement import's verifikat in a locked (never a closed) year; the year stays locked.
5. **Never delete documents linked to posted entries**: 7-year retention is a legal requirement.
6. **Money rounds with `api.money.round_ore()`** (the port of Accounted's `roundOre()` from `src/lib/money.ts`; `roundOre()` in `apps/web/src/lib/money.ts` on the web). A hand-rolled `Math.round(x * 100) / 100` rounds exact half-öre by binary representation (1.005 becomes 1.00, 10.075 becomes 10.07); where ported TS still does that, the port keeps it exact as `api.money.js_round2(x)` on `Decimal` (and the exact ports of `ore-rounding.ts` and SQL `round()` where the TS used those). Never `float` arithmetic on money in Python, and never `toFixed()` in TypeScript: it returns strings and rounds incorrectly. Both cause öre-level drift that breaks entry balance.
7. **Account numbers are strings** (`'1930'`, never `1930`). They are identifiers, not quantities; arithmetic on them is always a bug.

The `gnubok.allow_*` permission flags are set only through `api.common.db.sanctioned()`, by the service that replaces the SQL RPC which set them in Accounted.

General prohibitions:

- **Never modify an existing migration**: schemas already shipped; create a new revision. Never touch the enforcement triggers (Accounted migration 017: immutability, balance, period lock, retention); they are legally required. Porting Accounted's own changes to them is the exception (RULINGS 16): revision `0013_support_sie_removal` carries the branches of Accounted migration 20261120140000, each honoured only while `sanctioned()` holds a setting naming the import.
- **Core must work with every integration disabled.** Former Accounted extensions are modules with a per-company enable flag in `extension_data` (PLAN §4.8). Core code never assumes an integration is on, and keeps Accounted's core boundary (its `docs/EXTENSIONS.md`):
  - Core never imports from a former-extension package: `api.open_banking`, `api.skatteverket`, `api.shopify`, `api.woocommerce`, `api.zettle`, `api.stripe_payments`, `api.mail`, `api.whatsapp`, `api.push`, `api.company_lookup`, `api.mcp` (Accounted's `mcp-server` extension; MCP tools call core services, never the reverse). The integration's own module, its settings page and `api.integrations` are exempt, and so is the app wiring that mounts routers and servers (`api/app.py`, `api/api.py`) plus the wave-0 MCP framework's shared Auth0 verifier (`api.mcp.auth`, used by `api/rate_limit.py`); `api.models` holds every module's tables and is not the package. Extensions folded into a core package (outbound email's SMTP sending into the platform mailer, calendar into `tax`, document extraction into `documents`, invoice inbox into `supplier_invoices`, Arcim migration and cloud backup into `migration_providers`/`backup`) are gated by the flag, not by imports.
  - Core reaches integration behavior only through `api.integrations` (the registry plus the `extension_data` enable check) and behaves correctly when the lookup finds nothing enabled or registered.
  - The `FORTKNOX_INTEGRATIONS_ENABLED` setting (`INTEGRATIONS_ENABLED` in `api/settings.py`, read by `api.integrations.catalog.configured_extension_ids`) picks the enabled integrations: unset means Accounted's shipped set, empty means the core-only build. PLAN §4.8 requires a CI run of the suite with `FORTKNOX_INTEGRATIONS_ENABLED=` empty, and the boundary needs a `scripts/check.sh` import guard. Neither of those exists yet; both are open in `docs/port/FOLLOWUPS.md` (tooling).
- **Don't add dependencies without a line in `docs/port/DECISIONS.md`** beyond PLAN §3.3 and `docs/port/manifest/npm_deps.csv`. This is an AGPL-3.0-or-later project; license compatibility matters, and the dependency surface is audited.
- **Don't rename the wire identifiers** (PLAN §1 decision 2): MCP tool names `gnubok_*` with the `accounted_*` aliases, API key prefixes `gnubok_sk_`/`gnubok_inv_`, the `/api/v1` paths and response envelopes, voucher series codes, SIE and SRU field names, and the `gnubok-mcp` compatibility package. Renaming them breaks API keys, invites, existing MCP connections and the 142 skills that reference them. Only user-visible branding says Fortknox.
- **DB names stay Accounted's** (tables, columns, enums, CHECK values).
- **Keep the diff scoped to the request.** No drive-by refactors of untouched code.
- **A business rule has one definition.** Before writing a calculation, status, date, default or check, find the place that already defines it and call that; don't write a second copy.
- **Never use em dashes or en dashes** in code, comments, commit messages, or docs. Use a colon, comma, semicolon, or plain hyphen instead, whichever fits the sentence. Exception: a dash character that is the literal subject being parsed, matched, or documented (e.g. mojibake byte-mapping tables, a date-range separator regex) stays as-is.

## When Uncertain

- **Stop and ask; do not guess.** Especially for anything touching posted entries, the production database, money math, or Swedish tax law.
- **Swedish domain questions are never answered from training data.** Load the matching `swedish-*` skill (vat, accounting-compliance, invoice-compliance, payroll, year-end-closing, sie-import-export, sru-filing, financial-reporting, asset-accounting, project-accounting, tax-planning, ef-skatteplanering, e-invoicing, daily-bookkeeping, cash-register, inventory). During the port, Swedish domain logic is ported from Accounted's TS, never from memory.
- Scaffolding has skills; use them instead of improvising: `/db-migration` (migrations). API routes follow `.claude/rules/api-routes.md`, which loads automatically under `services/api/src/api/`.

## Fix From First Principles

A reported problem usually arrives with a proposed solution: the reporter's workaround, the issue author's fix shape, the obvious patch at the line that broke. Treat it as evidence about the pain, not as the spec. Before implementing, answer three questions and put the answers in the PR body:

1. **Why did the problem occur?** Name the mechanism, not the symptom. A wrong number in one place usually means the definition lives in several places; a bypassed check usually means the invariant lives only in application code; a confusing label usually means a field nobody reads. Fix at the level that stops the class of bug, not the instance that was reported.
2. **What could be removed or simplified instead?** A counter that cannot be wrong because it is gone, a policy dropped instead of a check added, one write path instead of a third copy of a formula, a constraint instead of a trigger. The solution with fewer states and less code wins unless something concrete needs the extra state.
3. **Is this the best solution, or just the proposed one?** Write down the alternative you considered and why you did not take it. When the better answer removes or changes something users see (a column, a field, a limit), state both options with a recommendation: that choice is the user's, and the PR should make it easy to take either way.

While the port is running, PLAN §1 decision 1 wins: translate, don't improve. A bug seen in Accounted's behavior is ported as-is and gets a line in `docs/port/FOLLOWUPS.md`.

## Commands

### Local services

```bash
cd services/api
docker compose up -d       # compose project "fortknox": Postgres 5442, Redis 6389 (128 DBs), MinIO 9010/9011, Mailpit 1035/8035
```

The stack is Fortknox's own. Never use the `api-db-1`/`api-redis-1` containers: they belong to the user's Bessel checkout at `/home/simon/dev/metron`.

### Backend

```bash
cd services/api

uv sync                    # Install dependencies
uv run task api            # Start API server (http://127.0.0.1:8100)
uv run task db_migrate     # Apply database migrations
uv run task worker         # Start background worker
uv run task test           # All tests, in parallel, with coverage
FORTKNOX_ENV=testing uv run python -m pytest src/api/tests/test_auth.py -q   # One file
uv run task lint           # Format + lint with autofix (ruff)

uv run alembic revision --autogenerate -m "<description>"  # Generate migration
```

Settings are `FORTKNOX_*` environment variables (`services/api/src/api/settings.py`, documented in `services/api/.env.example`). With `FORTKNOX_AUTH_MODE=dev` the API accepts `Authorization: Bearer dev:<email>` as that email's user; settings refuse dev mode outside development and testing. Tests and agent runs use it.

### Frontend

```bash
cd apps/web

pnpm install               # Install dependencies
pnpm dev                   # Start dev server (http://127.0.0.1:3001)
pnpm build                 # Build production bundle
pnpm test                  # Tests (vitest); one file: node_modules/.bin/vitest run <path>
node_modules/.bin/tsc --noEmit   # Types
```

The web app reads `FORTKNOX_*` build variables (`apps/web/.env.example`); only those listed in `vite.config.ts` reach the bundle. With `FORTKNOX_AUTH_MODE=dev` it signs in as `FORTKNOX_DEV_USER_EMAIL` without Auth0.

If `pnpm` fails with a mise "No version is set" error, use `corepack pnpm`.

### Client Generation

```bash
# From repo root: exports the OpenAPI spec, then regenerates the TypeScript client
make clients
make check-clients         # What CI runs: fails if the committed spec or client is stale
```

Run `make clients` after any change to an endpoint or schema and commit the result; CI fails until the spec and client match the API.

CI also fails on changes that break existing API clients: removing a response field, adding a required input, narrowing an enum. Make the change backward compatible, or add a `Breaking-API: <reason>` trailer to the commit when the break is intended. Check locally with `scripts/check_api_compat.sh origin/master`.

## How work flows

Several Claude sessions work on this repo at once, each in its own git worktree under `.claude/worktrees/`, either on its own branch off `origin/master` or on a detached checkout (the port's agents work detached and push with `git push origin HEAD:port/<module>`; see `docs/port/PLAN.md` §7.1).

- **Start**: in a fresh worktree, run `scripts/worktree-setup.sh` (env files from the main checkout, `pnpm install`, `uv sync`).
- **Stay in your worktree.** Make changes in a worktree; from one, never touch the main checkout (`/home/simon/dev/fortknox`), which is the user's. Branches and the stash are shared by all worktrees; a hook refuses a bare `git stash`/`git stash pop`, force pushes and pushes to master.
- **One task per branch**, kept small. Commit as you go.
- **Done means checked.** `scripts/check.sh` lints, formats and type-checks what the branch changed (the Stop hook runs it and won't let you stop while it fails). Also run the tests covering your change, and the app for UI changes when you can. Report the commands you ran and their results.
- **Tests must fail when the code is broken**: break the code a new test covers, watch it go red, restore.
- **Merging happens only when the user asks** (or, for the port, as `docs/port/PLAN.md` §7.1 authorizes). Then run `scripts/land.sh`: it merges `origin/master` in, runs `scripts/check.sh --full`, pushes, opens the pull request if needed, waits for CI and merges. Once `deploy.yml` runs on pushes (it is dispatch-only until switch-on) it also waits for the deploy. Never rebase or force-push a pushed branch. If a deploy fails, rerun it (`gh run rerun <id> --failed`) rather than fixing forward: a later push only deploys what it changed.
- **Migrations**: master must have at most one Alembic head. If master gained a migration since you branched, point yours at master's head (`down_revision`) instead of adding a merge revision.
- **Generated files** (`services/api/openapi.json`, `packages/client/src`): never resolve conflicts by hand; take either side and run `make clients`.
- **Shared local services**: the dev database belongs to master. Don't run a branch's migrations against it, or start a worker from a branch (it would take the main checkout's jobs). Tests are safe: each run gets databases of its own. If you run the API or web dev server, use a port other than 8100/3001.
- **Cleaning up**: `scripts/worktree-prune.sh` lists worktrees that can go (merged, or detached at a commit that is on origin, with no uncommitted changes and nothing running in them); `--remove` removes them.
- **Handing back**: say what changed, the branch or PR, and how you verified it.

### Definition of Done

Beyond "Done means checked" above (Accounted's definition of done, mapped to this stack):

1. New or changed logic in a service or endpoint has tests: auth 401, validation 400, 404, happy path, against real Postgres rather than mocks.
2. Any change to a trigger, kept SQL function, DEFERRABLE constraint or `sanctioned()` flag ships with an integrity test (`services/api/src/api/tests/integrity/`).
3. New UI strings exist in **both** `apps/web/src/messages/sv.json` and `apps/web/src/messages/en.json`.
4. If you edited an atom `SKILL.md` (`swedish-*`, `industry/*`, `modifier/*`), the `agent_atom_registry` seed was regenerated.
5. Commits are conventional (`feat:`/`fix:`/`refactor:`/`test:`/`docs:`, or `port(<module>):` for the port) and atomic.
6. **The last mile is verified in-session, not assumed.** Whatever was built is confirmed switched on before the session ends (migration applied, scheduled job observed firing, script actually executed, feature reachable). An integration with an external provider is live only after one real transaction has been observed end to end and a scheduled contract test passes. If switch-on must wait (PLAN §9), the final output states exactly what is NOT live yet and who flips it.
7. The PR body answers the three questions in [Fix From First Principles](#fix-from-first-principles).

## Architecture

### Backend Structure

- **`services/api/src/api/`**: Code organized into modules (`auth/`, `users/`, `mcp/`, and the ported domains as they land)
  - Each module typically contains:
    - `endpoints.py`: FastAPI route handlers
    - `service.py`: Business logic layer
    - `repository.py`: Database access layer (SQLAlchemy)
    - `schemas.py`: Pydantic models for API validation
    - `jobs.py`: Dramatiq actors and crons, imported from `api/jobs.py`
  - **`models/`**: Global SQLAlchemy models (exception to modular structure)
  - **`mcp/`**: the MCP server framework; each module adds its tools in `mcp/tools/`
  - **`migrations/`**: Alembic database migrations

### Domain

- **Journal entry lifecycle** (ported from Accounted's `createDraftEntry()` / `commitEntry()` / `createJournalEntry()`): create a draft, then `commit_entry()` assigns the voucher number atomically; the combined call does both. Everything accounting-shaped routes through `api.bookkeeping.engine`.
- **Tenancy**: every business table has `company_id`. `RequestContext` resolves the active company from `user_preferences.active_company_id` (authoritative), falling back to the first non-archived membership. Models with `company_id` inherit `CompanyScoped`, whose ORM hook filters every query; repositories still filter by `company_id` explicitly. Cross-company work uses `unscoped(reason=...)` from allowlisted files only (PLAN §4.2).
- **Auth**: Auth0 login with TOTP MFA, enforced in `RequestContext` from the token's `amr`/`acr` (step-up policy, `FORTKNOX_REQUIRE_MFA`, BankID exemption, `FORTKNOX_SELF_HOSTED`). API-key (`gnubok_sk_`) and MCP surfaces are exempt from the session timeouts. Never authenticate by hand in a route.
- **Events**: `api.events.bus`, with handlers registered explicitly in each module's `handlers.py` and imported by `api/events/registry.py`.
- **Crons**: APScheduler triggers enqueueing Dramatiq actors (`api/worker`), no HTTP cron endpoints.
- **MCP server**: the bookkeeping engine is exposed as 150+ `gnubok_*` tools (`api/mcp/`), authenticated by Auth0 (DCR) or `gnubok_sk_` API keys.
- **User-facing errors are Swedish**, in the canonical `{ error: { code, message, message_en } }` envelope.

### Frontend Structure

- **`apps/web/`**: Vite+ / TanStack Start SPA
- **`packages/`**: Shared packages
  - `ui/`: shadcn components (Radix UI + Tailwind v4)
  - `client/`: Auto-generated TypeScript API client (@hey-api/openapi-ts)

## Development Guidelines

### General

- Keep comments to the minimum, code should be self-explanatory.

### Backend

- Follow modular structure with service/repository pattern
- Use SQLAlchemy ORM consistently
- Proper async/await patterns with AsyncSession
- Repository methods should accept domain objects over IDs when available
- Include HTTP status codes in custom exceptions
- Use dependency injection for database sessions
- All DB queries should be in the Repository class. Use the right repository class.

Never call `session.commit()` directly in business logic. The API backend automatically commits the session at the end of each request, and background workers commit the session at the end of each task. Use `session.flush()` if you need to trigger constraints or fill server defaults.

### Frontend

- TanStack Query for data fetching, TanStack Router for routing, TanStack Form for forms
- UI components from shared `@fortknox/ui` package (shadcn/Radix)
- Tailwind CSS v4 for styling
- File-based routing under `src/routes/`

### Testing

- Backend: pytest with class-based test organization
- Use existing fixtures and avoid redundant setup
- Mock external services appropriately

Write code at the level of a well-run production monorepo.

## Detail Loads On Demand

Don't duplicate these here; they auto-load when you touch matching paths:

- `.claude/rules/design.md`: points at `DESIGN.md`, the design system and locked tokens (`apps/web/src/**`, `packages/ui/src/**`)
- `.claude/rules/i18n.md`: sv/en conventions, "stays Swedish" surfaces
- `.claude/rules/api-routes.md`: `RequestContext` route pattern, endpoint map (`services/api/src/api/**/endpoints.py`)
- `.claude/rules/database.md`: migration rules, key tables/RPCs/triggers, integrity tests (`services/api/migrations/**`, `services/api/src/api/models/**`)
- `.claude/rules/mcp-server.md`: MCP tool authoring, staged-operation pattern, Auth0 connector auth
- `.claude/rules/bookkeeping.md`: BAS accounts, VAT treatments/rutor, core bookkeeping services
- `.claude/rules/legal-forms.md`: capability profiles, never `== "aktiebolag"` at call sites; contract in `docs/LEGAL-FORMS.md`

## Decision Log

When you make a non-obvious choice (picked approach A over B, declined a dependency, stopped because a rule here forbade something), append one line of at most 300 characters to `DECISIONS.md` (repo root): `[YYYY-MM-DD] <decision>: <why>`; the detail belongs in the PR body. Check that file before re-litigating a past decision. Decisions about the port itself (dependencies, deviations from `docs/port/PLAN.md`) go in `docs/port/DECISIONS.md` instead.
