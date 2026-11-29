# Accounted -> Fortknox port plan

Port every feature of Accounted (the pinned tree `/home/simon/.cache/fortknox/accounted-f55bc8614`, Next.js + Supabase, AGPL-3.0) onto Fortknox's
stack: Python/FastAPI API, Dramatiq + APScheduler worker, PostgreSQL, Redis, TanStack Start web app, all
inherited from Bessel. No desktop, iOS, landing or monitor app.

This document is the contract for every executor (human or agent). `EXECUTOR.md` is the per-chunk
protocol; `manifest/` is the checklist; `workflows/` holds the scripts that drive the execution.

## 1. Decisions (made with the user on 2026-11-15)

| Topic | Decision |
|---|---|
| Backend language | **Python, everything.** All TS business logic and all PL/pgSQL RPCs move to Python services. Only integrity triggers stay in SQL (§4.3). |
| Bessel code | **Strip to skeleton.** Delete every Bessel domain module and the desktop, iOS, landing and monitor apps; keep infra (§3). |
| Tenancy | **Full multi-tenant SaaS:** companies, members, invitations, teams and byrå portal, Stripe subscription billing, entitlements, white-label. |
| Data | **Start fresh.** No ETL. Books arrive through the ported SIE and provider imports. |
| Auth | **Auth0** for web login, MFA and MCP OAuth (DCR), reusing Bessel's tenant with a new application and API. API keys live in our own table. |
| Extensions | **Flatten into modules**, with per-company enable flags in `extension_data` (§4.8). |
| Extra surfaces | Port all of them: the MCP server (300 tools), the CLI and npm MCP bridges, the Claude plugin, skills and packs, and the public pages and docs (llms.txt, /docs, DPA, privacy, invoice-action, payslip, sandbox). |
| i18n | **sv + en**, both catalogs. User-facing errors stay Swedish. |
| Hosting | **Same VPS pattern as Bessel, publicly reachable.** Docker compose, Traefik, GHCR images, on Fortknox's own domain (placeholder `fortknox.example`, set at switch-on). |
| Repo | `github.com/simonri/fortknox` (private). `master` is Bessel's history. The `bessel` remote is kept read-only for reference. |
| Vendors | AI via **OpenRouter**. Files on **S3** (MinIO in dev). Email over **SMTP** (Mailpit in dev). **PostHog + Sentry** kept. Enable Banking, Stripe, Qvalia, Skatteverket, TIC, Bolagsverket, Shopify, WooCommerce, Zettle and WhatsApp keep their current APIs. |
| Naming | Product **Fortknox**, packages `@fortknox/*`, env prefix `FORTKNOX_`, images `ghcr.io/simonri/fortknox-*`. |
| Tests | **Port behavior for all modules.** Every original test case is translated (pytest on api, vitest on web), not dropped. Golden-number parity tests are mandatory for accounting and tax outputs (§6). |
| Credentials | **Build fully, switch on later.** Everything runs locally with dev auth and fake vendors. §9 lists what the user flips on. |
| Frontend | **Port components and rewire data.** Keep Accounted's look and tokens, replace Supabase, server actions and server components with `@fortknox/client` + TanStack Query. |
| Execution | **Multi-agent workflow**, wave by wave (§7). |

Decisions the plan makes itself (executors must not re-decide them):

1. **Translate, don't improve.** The port preserves behavior, including quirks. Rounding, ordering, labels, error texts and edge cases match Accounted. When an executor sees a bug, it ports the behavior anyway and appends a line to `docs/port/FOLLOWUPS.md`.
2. **Wire identifiers keep their old names:**
   - MCP tool names `gnubok_*`, with the `accounted_*` aliases.
   - API key prefixes `gnubok_sk_` and `gnubok_inv_`.
   - The `/api/v1` paths and response envelopes.
   - Voucher series codes, SIE and SRU field names.

   The skill bodies (agent_atom_registry), the Claude plugin, the CLI and the npm bridges reference them, so renaming would ripple through 142 skills. Only user-visible branding says Fortknox.
3. **DB names stay Accounted's.** That covers tables, columns, enums and CHECK values (from `schema/accounted_public_schema.sql`). Models use Accounted's `created_at`/`updated_at`, not Bessel's `TimestampedModel`/soft delete.
4. **URLs:**
   - Internal API routes move under the FastAPI app with the same paths minus the `/api` prefix (`/api/invoices/[id]` becomes `/invoices/{id}`).
   - `/api/v1/*` stays byte-compatible and is mounted at `/api/v1` as well as `/v1`.
   - Web routes keep Accounted's URL paths, including the Swedish slugs.
5. **No new dependency outside `manifest/npm_deps.csv`'s replacement column** or the list in §3.3 without a line in `docs/port/DECISIONS.md`. Every dependency must be AGPL-compatible.
6. **Legal invariants are non-negotiable.** These are Accounted's hard rules 1-7 (journal immutability and the two rättelse paths, engine-only journal writes, balance, period locks, 7-year document retention, money math, string account numbers). They carry over verbatim into Fortknox's `CLAUDE.md`.

## 2. Scale (from `manifest/`, regenerate with `tools/inventory.py`)

| Item | Count |
|---|---|
| Source files tracked | 12,712 (about 3.0M lines incl. docs, 736 chunks of at most 3.5k lines; 6,857 files and 349 chunks at `b0b481b9d`) |
| API routes | 1,326 (387 under `/api/v1`) |
| Pages | 184 |
| MCP tools | 492 |
| Crons | 69 (66 Vercel + 3 pg_cron) |
| Events | 101 |
| Test files | 5,685 |
| DB tables / functions / triggers / RLS policies | 365 / 1,115 / 880 / 816 (229 / 683 / 504 / 575 at `b0b481b9d`) |
| i18n namespaces | 304 (sv + en) |

Modules and waves are defined in `modules.toml`. The generated briefs are in `modules/<id>.md`.

| Wave | Modules |
|---|---|
| 0 Foundation | platform, auth, tenancy, events, web_shell, integrations_core, dev_knowledge, tooling |
| 1 Ledger core | ledger, bookkeeping, documents |
| 2 Registers and bank | parties, banking, reconciliation |
| 3 Sales, purchases, payroll | invoicing, purchasing, salary, assets |
| 4 Tax and reporting | vat, tax, skatteverket, reports, closing |
| 5 Integrations | import_export, peppol, webshops, channels, company_lookup, billing, onboarding, corporate |
| 6 Agent surfaces | agent, arkiv, mcp, public_api, workspace |
| 7 Integration | stub burn-down, end-to-end, parity sweep, deploy (§7.4) |

Accounted's lib imports are cyclic across domains (`manifest/module_deps.csv`, `direction=forward_ref`). Waves therefore order the work for testability; they do not mean a module has no later-wave dependency. Cross-module calls are handled by the stub registry (§4.10).

## 3. Target repository layout

```
apps/web/                      TanStack Start SPA (@fortknox/web), routes mirror Accounted URLs
packages/ui/                   @fortknox/ui: Bessel's shadcn kit + Accounted's src/components/ui merged; Accounted tokens win
packages/client/               @fortknox/client: generated from services/api/openapi.json (make clients)
packages/tsconfig/             shared tsconfig
packages/accounted-cli/        ported from Accounted packages/ (module mcp), base URL -> Fortknox
packages/accounted-mcp/, packages/gnubok-mcp/, packages/connect-contract/, packages/claude-plugin/
services/api/
  src/api/<module>/            endpoints.py, service.py, repository.py, schemas.py (+ jobs.py, pdf/, fixtures)
  src/api/models/              SQLAlchemy models, one file per table group, generated then curated
  src/api/mcp/                 MCP server (Bessel framework) with all gnubok_* tools
  migrations/                  Alembic: one baseline + reference seed, then normal revisions
  src/api/tests/<module>/      pytest, class-based, real Postgres per test run (Bessel's slot fixture)
  src/api/tests/parity/        golden fixtures recorded from Accounted (§6)
docs/port/                     this plan, manifest, schema snapshot, tools, workflows
skills/, packs/                carried over (served by api: agent atoms, booking packs)
.claude/                       Fortknox hooks + Accounted rules and swedish-* skills, adapted to Python paths
```

### 3.1 Removed from Bessel

These go:

- `apps/desktop`, `apps/ios`, `apps/landing`, `services/monitor`, `packages/axi`.
- The CI workflows `ios.yml`, `release-desktop.yml` and `deploy-landing.yml`.
- The Makefile iOS targets, `scripts/generate_swift_models.py`, and the Swift step in `scripts/generate_clients.sh` and `check_clients.sh`.
- `run.sh`'s metron paths.
- Every API module not listed in §3.2, with its models, tests and MCP tools.

The Bessel migrations are replaced by the Fortknox baseline: delete `migrations/versions/*` and start a fresh history. The client-compat check (`check_api_compat.sh`) stays, but its baseline resets once the first Fortknox API lands.

### 3.2 Kept from Bessel (renamed bessel -> fortknox)

These stay:

- `api/` infra: `app.py`, `api.py`, `settings.py`, `postgres.py`, `redis.py`, `logging.py`, `sentry.py`, `cors.py`, `middlewares.py`, `exception_handlers.py`, `exceptions.py`, `idempotency.py`, `rate_limit.py`, `openapi.py`, `health.py`, `worker/` (Dramatiq + APScheduler), `auth/` (Auth0 JWKS), `users/` (rewritten to the Accounted user model), `mcp/` framework (server, auth, context, without Bessel tools), `notifications/` (rewritten as channels/push) and `common/`.
- On web: the shell, providers, auth hook, query client, the build and serve scripts, and the Dockerfile.
- The tooling: `scripts/check.sh`, `land.sh`, `worktree-setup.sh`, `worktree-prune.sh`, `.claude/hooks` (with the metron path fixed to `/home/simon/dev/fortknox`), CI `ci.yml` and `deploy.yml`, and `docker-compose.prod.yml` (renamed, public Traefik router, no Tailscale allowlist).

### 3.3 New runtime dependencies (pre-approved)

- API: `weasyprint`, `jinja2`, `pypdf`, `segno`, `rapidfuzz`, `pyyaml`, `aiosmtplib`, `pywebpush`, `stripe`, `python-docx`, `odfpy`, `lxml`, `pgvector`, `posthog`, `pyotp` (only if Auth0 MFA cannot express a flow), `xmlschema` (Peppol, iXBRL, pain.001 validation).
- API dev: `sqlacodegen` (model generation, one-off).
- Web: `use-intl`, `react-hook-form`, `@hookform/resolvers`, `zod`, `recharts`, `react-markdown`, `remark-gfm`, `framer-motion`, `fuse.js`, `posthog-js`, `three`.

## 4. Cross-cutting architecture (built in wave 0, used by everything)

### 4.1 Database baseline

Source: `schema/accounted_public_schema.sql`, the `pg_dump --schema-only` of all migrations replayed on `supabase/postgres:15.8.1.060` (1,088 at `b0b481b9d`, which the baseline revisions below were built from; 1,716 at the current pin `f55bc8614`, whose changes land as `platform.schema` chunks, see section 7). Schema-level pg_cron/storage/auth/vault objects are excluded. Reference data is in `schema/accounted_seed_data.sql`; it covers agent_atom_registry, processing_event_types, booking_template_library, skattekonto_rules, currencies, ai_model_prices and salary_payroll_config.

Steps:

1. **Postgres image.** Use `pgvector/pgvector:pg16` in dev, test and prod, with the extensions `uuid-ossp`, `pgcrypto`, `btree_gist`, `pg_trgm` and `vector`. Drop the Supabase-only schemas: graphql, vault, pgjwt and pg_stat_statements as a dependency.
2. **Users table.** Add `users` (id uuid = our user id, `auth0_sub` unique, email, email_verified, created_at, deleted_at, has_password). Every FK to `auth.users` is repointed to `users`. Keep the tombstone semantics: accounts are erased, not deleted (`erase_user_personal_data` logic is ported).
3. **Session context shim.**
   - Create schema `app` with the functions `app.current_user_id()`, `app.current_company_id()`, `app.actor_type()` and `app.actor_label()`. They read `current_setting('app.user_id', true)` and so on.
   - Rewrite every kept SQL function so that `auth.uid()`, `auth.jwt()`, `auth.role()`, `request.jwt.claims` and `gnubok.actor_*` read these instead.
   - Permission flags such as `gnubok.allow_delete`, `allow_line_rattelse`, `allow_metadata_rattelse`, `allow_posted_cancel`, `allow_supersede`, `allow_dimension_retag`, `allow_source_type_retag`, `allow_correction_relink`, `sandbox_cleanup`, `app.sie_repair_job` and `accounted.peppol_projection_update` keep their names. The Python services that replace the RPCs set them with `SET LOCAL` inside the same transaction (helper `api.common.db.sanctioned(session, *flags)`).
4. **RLS dropped.** No policies, no `anon`/`authenticated`/`service_role` roles, no GRANT bookkeeping. Tenancy moves to the app (§4.2). Each of the 575 policies is a manifest row, closed by a tenancy test (§4.2).
5. **Functions, split by `db_objects.csv` disposition:**

   | Disposition | Count | What happens |
   |---|---|---|
   | `sql_integrity` | 132 | Kept in SQL as `alembic_utils` PGFunction/PGTrigger entities. |
   | `sql_keep` | 1 | Kept in SQL (`update_updated_at_column`). |
   | `python_service` | 177 | Called as RPCs from TS. Ported to Python services and dropped from SQL. |
   | `python_job` | 2 | pg_cron jobs, become worker crons. |
   | `drop_rls_helper` | 6 | Removed, replaced by tenancy. |
   | `python_or_sql_review` | 365 | Settled in wave 0 by the baseline executor (rule below). |

   For the 365 `python_or_sql_review` functions:
   - A trigger that enforces or derives integrity or audit state stays in SQL. That covers write_audit_log, sync_team_member_to_companies, denormalized counters and status projections. Python write paths cannot be the only guard while other paths exist.
   - A trigger with external side effects moves to Python as an event handler. Such triggers enqueue work, send something, or call net.
   - Non-trigger helpers called only by kept SQL stay SQL. Helpers called by ported RPCs move with them.

   Every decision is written back into `db_objects.csv` (`disposition` + `notes`).
6. **Constraints.** Keep every constraint, index, CHECK, DEFERRABLE constraint trigger (`check_balance_on_post`, `check_balance_on_posted_insert`), and the unique `uq_journal_entries_voucher_number`.
7. **Models.** Generate them with `sqlacodegen` against a DB built from the baseline. Curate into `api/models/<group>.py` with `Decimal` for numeric, `str` for account numbers, and PG enums/CHECKs mirrored as `StrEnum`. Do not use `Base.metadata.create_all` anywhere; Alembic owns the schema. Tests build the DB with `alembic upgrade head`.
8. **Revisions.** The baseline is one Alembic revision (`0001_baseline`) holding the curated SQL. The seed is `0002_reference_data`. Later schema changes are normal autogenerate revisions. Kept SQL functions and triggers are managed with alembic_utils so autogenerate sees them.
9. **Gate.** The wave-0 gate is a schema diff. `tools/schema_diff.sh` dumps the Fortknox DB and diffs it against the Accounted dump, filtered to tables, columns, types, constraints, indexes and kept triggers. The diff must be empty except for the documented removals (RLS, roles, grants, auth/storage, ported functions).

### 4.2 Tenancy and request context

- **Company context.** `RequestContext` (FastAPI dependency) holds `user`, `company_id`, `role`, `actor_type` (`user` | `api_key` | `mcp` | `agent` | `system` | `cron`), `actor_label`, `auth_method`, `aal`, `scopes`.
  - The active company comes from `user_preferences.active_company_id`, which is authoritative, as in Accounted's middleware.
  - If that is unset, it falls back to the first non-archived membership.
  - `/api/v1` and MCP use the explicit company id or company routing from the key or token, verified against membership.
- **Transaction context.** An `after_begin` session event runs `SET LOCAL app.user_id/app.company_id/app.actor_type/app.actor_label` for every transaction, so audit and integrity triggers see the actor.
- **Scoped reads.**
  - Every model with a `company_id` column inherits `CompanyScoped`.
  - A `do_orm_execute` hook adds `with_loader_criteria(CompanyScoped, company_id == ctx.company_id)` to every ORM SELECT, UPDATE and DELETE.
  - Repositories still filter explicitly, as defense in depth, mirroring Accounted.
  - Cross-company work uses `async with unscoped(reason=...)`: crons, byrå portfolio, team sync and the sandbox cleanup. A guard in `scripts/check.sh` fails on `unscoped(` outside an allowlist file.
- **Permission checks.** RLS policies with role conditions become service-level checks in `api/companies/permissions.py`. Examples are owner/admin-only writes, team-consultant access and viewer read-only.
- **Tests.**
  - A generic parametrized test asserts that a member of company A gets 404 for every scoped table's read and write routes on company B.
  - Each policy row in the manifest is closed by naming the test that covers it.
- **Workers.** Dramatiq actors receive `company_id` and `actor` explicitly and enter the same context before touching the DB.

### 4.3 Bookkeeping engine invariants in Python

- `api/bookkeeping/engine.py` is the only writer of `journal_entries` and `journal_entry_lines`. A `scripts/check.sh` guard fails on inserts into those models elsewhere.
- **`commit_entry`** (port of `commit_journal_entry`), in a single transaction:
  1. Lock the entry row `FOR UPDATE`.
  2. Validate draft status, period and lock date. The SQL triggers enforce these again.
  3. Upsert `voucher_sequences` and select it `FOR UPDATE`.
  4. Take the next number and set it with status `posted`.
  5. Rely on `uq_journal_entries_voucher_number` and the deferred balance constraint trigger as the DB backstop.

  The gap rules (BFNAR 2013:2, `voucher_gap_explanations`, `detect_voucher_gaps`) are ported as-is.
- **Storno and rättelse.** `reverse_entry`, `correct_entry`, `correct_entry_metadata` and `correct_entry_lines_inline` set the same `gnubok.allow_*` flags with `SET LOCAL` that the original SQL RPCs set. The immutability triggers are unchanged, and the `journal_entry_rattelse_log` stays immutable.
- **Money.** Use `Decimal` end to end, never float.
  - `api.money.js_round2(x)` reproduces `Math.round(x * 100) / 100` exactly: convert to float, multiply by 100, then `math.floor(v + 0.5)`, then divide by 100 and return a Decimal. It is used wherever the TS used that idiom.
  - Where the TS used `ore-rounding.ts` or SQL `round()`, port those exactly.
  - A parity test feeds `js_round2` 100k random and edge values recorded from Node.
- Account numbers are `str` in models, schemas and the client.

### 4.4 Auth

- **Web.**
  - Login uses Auth0 Universal Login (email+password), on Bessel's tenant with a new SPA app plus an API audience `https://api.fortknox.example`.
  - The API verifies the JWT (Bessel's JWKS client) and upserts `users` by `sub`.
  - MFA uses Auth0 MFA (TOTP). The step-up policy (`mfaStepUpApplies`, `FORTKNOX_REQUIRE_MFA`, BankID exemption, `FORTKNOX_SELF_HOSTED`) is enforced in `RequestContext` from the token's `amr`/`acr` claims. Routes needing AAL2 get 403 `mfa_required`, and the web app triggers an Auth0 step-up.
  - Session idle and absolute timeouts are ported as server-checked claims (`auth_time`, last-activity in Redis). API-key and MCP surfaces are exempt.
- **Dev auth.** `FORTKNOX_AUTH_MODE=dev` accepts `Authorization: Bearer dev:<email>` and maps it to a seeded user. It is refused unless `FORTKNOX_ENV in (development, testing)`. All tests and agent runs use it.
- **API keys.**
  - Keys are `gnubok_sk_...`, stored as SHA-256 in `api_keys` with scopes and RPM.
  - The atomic `validate_and_increment_api_key` is ported to Redis plus a DB update.
  - Invites use `gnubok_inv_`.
- **BankID** (TIC Identity API).
  - Port `bankid_identities` linking, verification and signing through TIC directly.
  - BankID *login* is an Auth0 custom OIDC/social connection to TIC if TIC exposes OIDC.
  - Otherwise the API verifies the BankID session, then exchanges it for an Auth0 session through an Auth0 Action that trusts an API-signed assertion.
  - Build the adapter and fake. The choice between these two paths is on the §9 checklist.
- **MCP OAuth.** Accounted's own OAuth 2.1 server (`api/mcp-oauth`, `oauth_used_codes`, the oauth-clients settings) is replaced by Auth0 DCR, exactly like Bessel's MCP.
  - The `.well-known/oauth-protected-resource` and `oauth-authorization-server` routes are served by the API and point at Auth0.
  - The settings UI for OAuth clients lists Auth0-registered clients for the company through the Auth0 Management API (fake in dev).
  - These rows are closed as "replaced" with notes, not dropped.

### 4.5 Events, jobs and crons

- `api/events/bus.py` is an in-process typed bus with the same 84 event types (`manifest/events.csv`) as pydantic models. `emit()` runs sync handlers in the transaction and enqueues a Dramatiq actor per async handler. Handler registration is explicit at import time in each module's `handlers.py`, all imported by `api/events/registry.py`. That fixes Accounted's "forgot ensureInitialized" class of bugs by construction.
- `event_log` keeps its 30-day TTL cleanup cron.
- Crons: each of the 45 rows in `manifest/crons.csv` becomes an APScheduler cron trigger (same schedule, Europe/Stockholm unless the TS says UTC) enqueueing a Dramatiq actor. No HTTP cron endpoints and no `CRON_SECRET`. The `/cron` routes are closed as replaced by the actor name.
- Webhooks out (`automation_webhooks`): the claim, sign, retry and dispatch logic is ported as a per-minute cron plus an actor.

### 4.6 Files, PDFs, mail, AI

- **Storage.** `api/storage` wraps S3 (boto3) with the same object keys Accounted uses (`company/<id>/...`). Dev and test use MinIO in compose. WORM is kept: `document_attachments` rows linked to posted entries cannot be deleted (SQL trigger), and the S3 bucket has versioning on; Object Lock is on the §9 checklist.
- **PDFs.** Every `*-pdf-template.tsx` and react-pdf document becomes a Jinja2 HTML template rendered by WeasyPrint. Fonts come from Accounted's `public/fonts` and the invoice fonts setting. Tests extract the text (pypdfium2) and compare it with the text from the TS-rendered PDF for the same fixture (§6).
- **Byte-exact outputs** must match Accounted byte for byte on parity fixtures: pain.001 betalfil, SIE, SRU, eSKD, AGI XML, Peppol UBL and iXBRL.
- **Mail.** `api/mailer` sends over SMTP (aiosmtplib), using Accounted's templates. Inbound mail (invoice inbox, mail extension) uses the provider-agnostic inbound webhook endpoint plus IMAP polling. The Resend inbound format is kept as one adapter so either works.
- **AI.** `api/ai` is an OpenRouter client with tool use, streaming (SSE to the web app), cost tracking into `ai_usage_*` and `ai_model_prices`, and the model choices Accounted makes, mapped to `anthropic/*` OpenRouter ids. Every AI call has a fake for tests that returns recorded responses.

### 4.7 Web app

- **Routes.** `apps/web/src/routes/_app/...` mirrors Accounted URLs. Next.js `page.tsx` becomes a route file; `layout.tsx` becomes a layout route; `loading.tsx` becomes `pendingComponent`.
- **Data.**
  - Server components that read Supabase become TanStack Query hooks over `@fortknox/client`.
  - Server actions become mutations.
  - `next/navigation` becomes TanStack Router.
  - `next/image` and `next/link` are replaced by plain or router equivalents.
- **i18n.** `use-intl` with `src/messages/sv.json` and `en.json` copied verbatim. The locale comes from `user_preferences` (the `/user/locale` route). Every new string goes in both catalogs.
- **Design.** Accounted's `globals.css` tokens and `.claude/rules/design.md` become Fortknox's `DESIGN.md`, replacing Bessel's.
- **Tests.** Accounted's component tests are ported to vitest. UI changes are checked with the `run` skill (browser screenshot) per module.

### 4.8 Former extensions

Each former extension is a normal module (see `modules.toml`):

- Enablement is per company in `extension_data` (the same table), surfaced at `/settings/...` and `/extensions`.
- `integrations_core` provides the registry the settings UI lists, sector routing and credential encryption (Bessel's `FORTKNOX_CREDENTIALS_ENCRYPTION_KEY` Fernet helper).
- Core must still work with every integration disabled. CI runs the test suite once with `FORTKNOX_INTEGRATIONS_ENABLED=` (empty), as Accounted's core-build does.

### 4.9 API surface and clients

- The internal routes are reshaped to FastAPI conventions under the same paths minus `/api`. Request and response shapes stay those of the TS routes (Zod schemas become pydantic), so the ported web components need minimal change.
- `/api/v1` stays byte-compatible with Accounted's OpenAPI. Its `openapi.json` snapshot test (`src/lib/api/v1/__tests__/spec-snapshot.test.ts`) is ported as a pytest diff against `docs/port/schema/accounted_v1_openapi.json`, exported once from Accounted in wave 6.
- `make clients` regenerates `@fortknox/client` after every endpoint change; each chunk that adds endpoints runs it and commits the result.

### 4.10 Stub registry (cross-module calls)

When a chunk needs a function owned by a module that is not ported yet, the executor does two things:

1. It adds a typed stub in the owning module: `api/<owner>/service.py`, with the original signature, body `raise PortStub("<ts file>:<export>")`.
2. It adds a row to `docs/port/manifest/stubs/<needing module>.csv` (stub, owner module, needed by chunk, TS source). `inventory.py` unions these into `manifest/stubs.csv`.

Stubs may also be values or classes when something must import them before the owner lands (RULINGS.md, 2026-11-15). The owner module's executor replaces the stub with the real port. The owner closes the stub with a `stubs` row in its status overlay (`manifest/status/<module>.csv`). Wave 7 fails while `stubs.csv` has open rows or `PortStub` occurs in code. Tests that need a stub's behavior mark it `@pytest.mark.needs_stub("<stub>")`, and wave 7 unskips and runs them.

## 5. Module details that are easy to miss

- **bookkeeping:**
  - Packs (`packs/*.yaml`) load from the repo.
  - `booking_template_library` comes from the seed and the sync cron.
  - Storno and rättelse UI flows, voucher-gap explanation UI, accruals post-due cron.
  - `fix-cash-mismatch`, `no-doc-required`, `undo-year-end-closing` (script, now a CLI command `uv run python -m api.cli ...`).
- **ledger:** the BAS 2026 data (`src/lib/bookkeeping/bas-data`) becomes Python data modules generated by a script ported from `generate-bas-account-numbers.ts`. Seed per entity type (`seed_chart_of_accounts`) is ported to Python, and the taxonomy registry generator is ported.
- **documents:** the read, classify and jobs crons (every 1-5 minutes) become actors. HEIC conversion, SHA-256 verify and reanchor crons. AI extraction ownership flag (`DocumentExtractionOwner`).
- **salary:**
  - Tax tables come in through the ported `import-tax-tables` CLI against Skatteverket's published tables; tests use the recorded fixture.
  - Payslip tokenized public page and AGI XML.
- **import_export:**
  - SIE worker chunks (`import_sie_chunk`) run in Dramatiq with the same chunk size and resumability.
  - The provider migrations (Fortnox, Bokio, Briox, BL, Visma), Arcim migration worker crons and cloud backup auto-sync cron are all ported, with recorded API fixtures.
- **mcp:**
  - All 300 tools, plus the `accounted_*` aliases.
  - Staged operations through `pending_operations` with human approval in the web UI.
  - The tool namespace, reach and suggest logic, prompts, resources, widgets, tasks (`mcp_tasks`) and the guards: arg-guard, origin-guard, staging-pii-guard, unicode-escape-guard.
  - Bessel's 100-RPM-per-key rate limit is reused.
- **agent:** the skill atom registry is served from `agent_atom_registry` (seeded). `skills:generate` is ported as `scripts/generate_skill_bodies.py` with a CI `--check`.
- **public_api:** `/docs` API reference, `llms.txt` and `llms-full.txt` generated from the v1 spec and `src/lib/docs` content; `.well-known/skills/index.json`.
- **onboarding:** the sandbox demo company seed plus cleanup crons, and the `/sandbox` journey pages (three.js).
- **tenancy:** white-label domains (`src/lib/domains`), brand signup allowlist, byrå client landing and signup-access, team-to-company membership sync (SQL trigger kept).
- **billing:** Stripe subscriptions, entitlements, trial expiry dialog, the multi-user paywall (`multi-user-paywall.pg.test.ts`).
- **dev_knowledge:**
  - Accounted's `.claude/rules/*.md` and `.claude/skills/swedish-*` are copied into Fortknox `.claude/`, with paths rewritten to the Python layout.
  - Docs come along: `docs/LEGAL-FORMS.md`, `glossary.md`, `architecture.md` (rewritten), plus the compliance docs.
  - `LICENSE` (AGPL-3.0) and `NOTICE` are carried, and Fortknox becomes AGPL-3.0-or-later.
  - The loop skills (`loop-*`) that drive Accounted's GitHub and Vercel triage are closed as `dropped` with a note, since they target Accounted's infra.

## 6. Verification and parity

1. **Translated tests.** For every Accounted test file (`manifest/tests.csv`, 2,766 files), the owning chunk produces a pytest or vitest file whose case count matches, recorded in the row's notes as `cases n/m`. A case may be dropped only when it tests Supabase/Next plumbing that no longer exists, with a one-line reason in notes. pg-real tests become pytest tests against the real DB (Bessel fixtures). tool-pg tests become MCP tool tests over the real API.
2. **Golden parity.** Accounted's behavior is the oracle. In wave 0, `tools/parity/` gets a Node harness: `node tools/parity/run.mjs <accounted export> <fixture.json>`, run with `tsx` inside a disposable copy of the Accounted repo (`npm ci` once). It calls pure TS functions and writes `expected.json`.
   - Python parity tests load the same fixture and compare.
   - Required for reports, VAT, SIE/SRU/INK2/NE/eSKD, salary and AGI, bokslut, the invoice math, rounding, the mapping engine, reconciliation matching, payment-file XML and Peppol UBL.
   - Functions that need a DB are covered by DB-level parity: seed the same SIE fixture into the Accounted replay DB (Supabase RPCs) and into Fortknox, then compare trial balance, ledgers and reports row for row. `scripts/parity-trial-balance-rpc.ts` is the starting point.
3. **Tenancy.** Every one of the 575 policies is closed by a test reference (§4.2).
4. **Schema.** The schema diff gate (§4.1).
5. **Manifest.** `python3 docs/port/tools/inventory.py --require-done` must pass at the end: every row of files, routes, pages, mcp_tools, crons, events, tests and db_objects has status `done`, `replaced` or `dropped` (the last two with notes).
6. **Per chunk.** `scripts/check.sh` plus the chunk's tests. **Per module:** the full module suite, `make check-clients`, and a web screenshot run of the module's pages via the `run` skill.

## 7. Execution

Manifest status lives in per-module overlay files, `manifest/status/<module>.csv`. `tools/inventory.py` merges them into the generated CSVs, so module branches never conflict on the manifest; regenerate after merging.

Statuses: `todo`, `done`, `replaced`, `dropped`, and two that a re-pin adds. `delta` is a row that was done at the previous pin and changed (or went away) upstream; it is open until its delta chunk brings the port to the new pin. `held` is a row waiting for the user's decision; it is open but in no chunk, so no workflow schedules it. A re-pin (README "Re-pinning") keeps every chunk id and its files: new files get new chunks numbered after the existing ones, and the delta rows of closed chunks are cut into `<module>.delta.NN` chunks (the module's wave, before its todo chunks) and, for schema objects, `platform.schema.NN` chunks (wave 0, before everything else), listed in `manifest/delta.csv`.

### 7.1 Branching and landing (durable authorization)

The user authorized autonomous execution on 2026-11-15. For this port, executors may open and merge PRs into `master` of `simonri/fortknox` through `scripts/land.sh` (CI must be green), without asking. The other rules still apply: never force-push, never push to the `bessel` remote, never rewrite pushed history.

- The orchestrating session runs in the main checkout `/home/simon/dev/fortknox`. It may fast-forward master there and, in task 0.1, write the gitignored env files. All other work happens in worktrees.
- Agents work on detached checkouts and push with `git push origin HEAD:port/<module>`. Only the landing agent creates the local branch (`git checkout -B`), because `land.sh` needs one.
- The local dev stack is Fortknox's own compose project from task 0.1: Postgres 5442, Redis 6389 with 128 DBs, MinIO 9010, Mailpit 1035/8035. Never use the `api-db-1`/`api-redis-1` containers, which belong to the user's Bessel checkout at `/home/simon/dev/metron`.
- The Accounted source is the pinned read-only tree `/home/simon/.cache/fortknox/accounted-f55bc8614` (`git archive` of `erp-mafia/accounted@f55bc8614`; `docs/port/PIN` names it, README "The pin"). The previous pin was `b0b481b9d`. `~/.cache/fortknox/accounted-src` is the clone both commits come from; it is only read, for `git diff` between pins. Nobody runs git or scripts in `/home/simon/dev/accounted`.
- One branch per module: `port/<module>`, from `master` at wave start.
- Chunks of one module run sequentially on that branch, each in its own worktree checkout of the branch, committing and pushing as they finish.
- When a module's chunks are done and the module gate passes, the module agent merges `origin/master` in and runs `scripts/land.sh`.
- Wave N+1 starts from master after all wave-N modules have landed.
- Conflicts in generated files (openapi.json, packages/client) are resolved by regenerating. Migration heads are kept linear by repointing `down_revision` to master's head.

### 7.2 Workflows

- `workflows/wave0_foundation.js` runs the wave-0 tasks in order (§7.3), each a dedicated agent with a verify step.
- `workflows/port_wave.js` (args `{wave, modules:[{id, chunks:[...]}]}`, produced by `python3 docs/port/tools/wave_args.py <wave>`) runs one module chain per module in parallel. For each chunk the stages are port, then adversarial verify, then fix (max 2 rounds). After the chunks come the module gate and the land.
- `workflows/wave7_integration.js` handles the stub burn-down, e2e, the parity sweep, the manifest `--require-done`, prod compose and the deploy dry run.

Running a workflow:

```
# in a Claude Code session at /home/simon/dev/fortknox (main checkout, master pulled)
Workflow({scriptPath: "docs/port/workflows/wave0_foundation.js"})
Workflow({scriptPath: "docs/port/workflows/port_wave.js", args: <output of tools/wave_args.py 1>})
... waves 2..6 ...
Workflow({scriptPath: "docs/port/workflows/wave7_integration.js"})
```

Waves 1-6 total roughly 280 chunk ports, each with a verifier, so expect 600-900 agent runs. Raise "Dynamic workflow size" in `/config` before starting, since the session default asks for under 10 agents per workflow. A wave can be re-run with `resumeFromRunId`; chunks whose status is already `done` in `chunks.csv` are skipped by `wave_args.py`.

### 7.3 Wave 0 tasks

`wave0_foundation.js` runs them in this order:

1. 0.1, then 0.3, then the harness part of 0.8, each as a bespoke task (port, verify, fix, land).
2. The wave-0 module chunks through `port_wave.js`, in three groups: dev_knowledge + platform (0.2, 0.4); auth + tenancy + events (0.5, 0.6); web_shell + integrations_core (0.7, 0.8).

Each module gate checks the "Done when" column below.

| # | Task | Done when |
|---|---|---|
| 0.1 | **Strip and rename.** Apply §3.1-3.2: rename bessel to fortknox everywhere (package names, env prefix, compose, CI, images, docs, hooks), set README and CLAUDE.md to Fortknox, carry AGPL LICENSE and NOTICE. Set up Fortknox's own dev stack and credential-free env files. Make `deploy.yml` dispatch-only and have `land.sh` skip the deploy wait. Reset the API-compat baseline (`Breaking-API:` trailer). Make `worktree-prune.sh --remove` handle detached worktrees. | `scripts/check.sh --full` is green, the API boots with zero domain modules, and the web app builds. |
| 0.2 | **dev_knowledge.** Port Accounted's hard rules, `.claude/rules`, the swedish-* skills and the legal-forms contract into Fortknox `CLAUDE.md` and `.claude/`. | Rules reference Python paths. |
| 0.3 | **DB baseline (§4.1)**, run as four sequential tasks on one branch: 0.3a baseline SQL + `app.*` shim + schema gate; 0.3b models in batches of about 40 tables; 0.3c dispositions in batches of about 50 functions; 0.3d integrity-trigger tests, then land. Users table, `app.*` shim, kept triggers and functions, models, seed, schema diff gate, and every `python_or_sql_review` disposition decided in `db_objects.csv`. | `alembic upgrade head` on an empty DB works, the schema diff is clean, and the integrity triggers are tested (ported pg tests for immutability, period lock, balance, retention, audit). |
| 0.4 | **Platform.** Money helpers + parity, errors (Swedish messages via `get-error-message` port), settings, storage (S3/MinIO), mailer (SMTP/Mailpit), OpenRouter AI client with fakes, idempotency, rate limits, audit actor plumbing, processing history, PDF rendering base, XML helpers, `api/lib/api` equivalents (validate body/query, sparse patch, content-disposition, pagination). | The platform test files listed in the manifest are ported and green. |
| 0.5 | **Auth and tenancy (§4.2, §4.4).** Auth0 + dev mode, users, preferences, API keys, MFA policy, session timeouts, companies, members, invitations, teams, permissions, `CompanyScoped` hook and `unscoped` guard, generic cross-tenant test. | The auth and tenancy chunks are ported. |
| 0.6 | **Events and jobs (§4.5).** Bus, registry, event_log, webhooks out, cron registry with all 45 schedules wired to placeholder actors that raise `PortStub` until their module lands. | Placeholders are registered in `stubs.csv`. |
| 0.7 | **Web shell (§4.7).** `@fortknox/ui` with the Accounted kit and tokens, i18n runtime with both catalogs, layout, navigation, auth (Auth0 + dev), company switcher, error pages, PWA manifest. | It builds and renders the empty dashboard shell. |
| 0.8 | **integrations_core and the parity harness (§4.8, §6.2).** | `tools/parity/run.mjs` can run a sample function (`ore-rounding`) and a Python test consumes it. |
| 0.9 | **Gate.** Regenerate the manifest, mark wave-0 rows done, land. | Wave 0 is on master. |

### 7.4 Wave 7 (integration)

1. **Stub burn-down.** Burn down `stubs.csv` until no `PortStub` remains, and unskip the `needs_stub` tests.
2. **End-to-end journeys** (browser plus API, dev auth):
   1. Sign up and onboard an aktiebolag and an enskild firma.
   2. Import a SIE file.
   3. Bank sync with the fake Enable Banking, then categorize and reconcile.
   4. Invoice, then send by email and Peppol (fake), then receive the payment.
   5. Supplier invoice through the inbox, then a betalfil.
   6. Salary run, then AGI.
   7. VAT declaration.
   8. Year-end with the annual report.
   9. SIE export.
   10. The MCP agent stages an entry, and a human approves it.
   11. Byrå consultant across two clients.
   12. Stripe subscription upgrade (test mode fake).
3. **Parity sweep.** Run every recorded golden fixture, plus DB-level trial-balance parity on three real-world SIE samples from Accounted's test fixtures.
4. `inventory.py --require-done` and the schema gate.
5. **Production.** `docker-compose.prod.yml` (api, worker, scheduler, web, postgres pgvector, redis, Traefik labels for `app.` and `api.` subdomains, public), `deploy.yml` building the images, backup and restore runbook in `docs/operations.md`.
6. **Hand-off.** Write `docs/port/STATUS.md`: what is live locally, and the §9 switch-on list.

## 8. Definition of done (whole port)

- Every manifest row is closed, with no open stub, and the schema gate is clean.
- All ported tests and all parity fixtures pass in CI, and the end-to-end journeys pass.
- `master` deploys to a staging compose locally (`docker compose -f docker-compose.prod.yml up` with dev credentials) and the journeys pass against it.
- `CLAUDE.md` describes Fortknox, not Bessel or Accounted, and contains the legal hard rules.

## 9. Switch-on checklist (the user's part)

1. **Domain and DNS.** Pick a domain (and reconsider "Fortknox" vs the Fortnox trademark before going public). Point `app.` and `api.` at the VPS, then set `FORTKNOX_FRONTEND_BASE_URL` and `FORTKNOX_API_BASE_URL`.
2. **Auth0.** In Bessel's tenant, create the SPA application "Fortknox" and the API `https://api.<domain>` plus the MCP resource `https://api.<domain>/mcp`. Enable MFA (TOTP) and DCR. Set `FORTKNOX_AUTH0_DOMAIN`, `_AUDIENCE` and `_CLIENT_ID`. Decide the BankID login path (§4.4).
3. **S3.** Create a bucket with versioning, plus Object Lock if wanted for WORM. Set the keys.
4. **SMTP.** Credentials and a sender domain with SPF and DKIM. Add an inbound mail route for the invoice inbox if wanted.
5. **OpenRouter.** API key.
6. **Vendor contracts and keys:**
   - Enable Banking (app id and key).
   - Stripe (billing account and webhook secret; payments extension keys per company are entered by users).
   - Qvalia (Peppol access point).
   - Skatteverket (API agreement and certificates; see `scripts/skv-cert-to-env.sh`).
   - TIC (company data and BankID).
   - Bolagsverket.
   - WhatsApp Business.
   - Shopify, WooCommerce and Zettle apps.
   - PostHog and Sentry DSNs.
7. **Secrets.** Add them to Infisical (`run.sh` path) or the VPS `.env`, then run `deploy.yml`.
8. **Live check.** Each integration counts as live only after one real transaction has been observed end to end (Accounted's rule). Record each in `docs/port/STATUS.md`.
