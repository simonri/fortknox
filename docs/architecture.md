# Architecture

Fortknox is a multi-tenant double-entry bookkeeping system built for Swedish accounting law, ported from Accounted (AGPL-3.0) onto a Python API and a TanStack web app. This document explains how the system is put together and why some parts are deliberately rigid. It is Accounted's `docs/architecture.md` rewritten for the Fortknox layout (PLAN §5 dev_knowledge); the binding design is [docs/port/PLAN.md](port/PLAN.md) sections 1 and 4, and the rules agents follow are in [CLAUDE.md](../CLAUDE.md) and [`.claude/rules/`](../.claude/rules/).

The port runs module by module (PLAN §7). Where this document names a package that a later module creates, it says which module owns it; check `docs/port/manifest/` for what has landed.

## Overview

- **API**: Python and FastAPI in `services/api/src/api/`, one package per domain (`docs/port/modules.toml` lists the target packages per module). All of Accounted's TypeScript business logic and its PL/pgSQL RPCs move to Python services; only the integrity triggers stay in SQL.
- **Worker**: Dramatiq actors with an APScheduler cron table (`services/api/src/api/worker/`), run from the API image. Accounted's HTTP cron routes become actors on the same schedules; there is no cron HTTP surface and no `CRON_SECRET`.
- **Database**: PostgreSQL (pgvector image) with Alembic migrations. The schema is Accounted's, with the same table, column, enum and CHECK names (PLAN §1 decision 3), minus RLS policies, Supabase roles and grants.
- **Auth**: Auth0 for web login and TOTP MFA, and Auth0 dynamic client registration for MCP OAuth (PLAN §4.4). API keys live in our own `api_keys` table.
- **Web**: TanStack Start and TanStack Router in `apps/web/`, data through `@fortknox/client` (generated from the API's OpenAPI) and TanStack Query. Tailwind with Accounted's tokens ([DESIGN.md](../DESIGN.md), components in `packages/ui/`). User-facing product language is Swedish and English (`use-intl`, the same keys as Accounted's `src/messages/{sv,en}.json`); user-facing errors stay Swedish.
- **Deployment**: one Docker Compose project on a VPS behind Traefik, images on GHCR ([DEPLOYMENT.md](DEPLOYMENT.md)).

## The bookkeeping engine

All accounting writes flow through one engine, `api.bookkeeping.engine` (the bookkeeping module's port of Accounted's `src/lib/bookkeeping/engine.ts`). No other code writes `journal_entries` or `journal_entry_lines`.

The journal entry lifecycle is draft, then commit:

1. Creating a draft writes an uncommitted entry that can still change.
2. `commit_entry` (the port of the `commit_journal_entry` RPC) posts it. In one transaction it locks the entry, validates status, period and lock date, takes the next number from `voucher_sequences` under `FOR UPDATE`, and sets status `posted`. Numbering stays sequential per series: Swedish law requires an unbroken, explainable voucher sequence. The unique `uq_journal_entries_voucher_number` index and the deferred balance constraint trigger are the database backstop.
3. A single call can do both steps.

Two invariants hold for every entry:

- Debits equal credits, and both sides are greater than zero.
- Once committed, an entry is never silently edited or deleted. BFL 5 kap. 5 § allows two correction paths, and the code has exactly those two:
  - Storno: `reverse_entry` cancels a voucher with a reversal entry and `correct_entry` replaces it. Always allowed.
  - Inline rättelse: `correct_entry_metadata` and `correct_entry_lines_inline` strike-and-replace inside the same voucher, keeping the original readable and writing an immutable who/when record to `journal_entry_rattelse_log`. Only while the period is open and unlocked; past a lock, close, or lock date, storno is the only path. A filed VAT or AGI declaration does not freeze the period: both paths stay open, and the VAT page shows every change made after filing (the port of Accounted's `src/lib/vat/filed-period-changes.ts`) so the declaration is corrected.

If a gap still occurs in a voucher series (for example around imported history), it must be documented, and the explanation is stored (`voucher_gap_explanations`), following BFNAR 2013:2.

## Legal enforcement lives in the database

The rules above are not conventions; they are enforced by PostgreSQL triggers, kept in SQL as `alembic_utils` entities (PLAN §4.1):

- Committed journal entries cannot be edited or deleted. The only changes the triggers permit are the controlled status transition used by the storno flow (marking an entry as reversed) and the audited inline-rättelse services above, which are refused once the period is locked or closed.
- Writes to closed or locked accounting periods are rejected, as are writes behind a company-wide lock date.
- Documents linked to posted entries cannot be deleted; Swedish law requires 7-year retention of accounting records.

Some triggers accept a controlled exception through a transaction-local flag (`gnubok.allow_delete`, `gnubok.allow_line_rattelse`, `gnubok.allow_metadata_rattelse`, and the rest listed in PLAN §4.1). The flags keep Accounted's names. Only the Python service that replaces the SQL RPC which set a flag may set it, with `SET LOCAL` inside the same transaction, through `api.common.db.sanctioned(session, *flags)`.

Application code never works around these triggers. If a code path hits one, the code path is wrong, not the trigger.

Two smaller invariants that show up everywhere in the codebase:

- Money is `Decimal` end to end, never float. Amounts round with `api.money.round_ore()`, the port of Accounted's `roundOre()` from `src/lib/money.ts` (`roundOre()` in `apps/web/src/lib/money.ts` on the web). Where ported TS still rounds with a hand-written `Math.round(x * 100) / 100`, Fortknox keeps it exact as `api.money.js_round2`; where Accounted used `ore-rounding.ts` or SQL `round()`, the port reproduces those. String-based rounding such as `toFixed()`, or a new hand-written `Math.round(x * 100) / 100`, drifts at the öre level and breaks entry balance.
- Account numbers are strings (`'1930'`, never `1930`) in models, schemas and the client. They are identifiers, not quantities.

## Multi-tenancy and security

Users belong to companies through `company_members`, and every business table carries a `company_id`. Accounted enforced the boundary with Row Level Security; Fortknox has no RLS and enforces it in the application (PLAN §4.2), in layers. The transaction context and the `CompanyScoped` base are in `services/api/src/api/common/db/context.py` and `models/base.py`; `RequestContext`, the scoped-read hook, `unscoped()` and the permission checks are the tenancy module's and not on this branch yet:

- **Request context**: `RequestContext` (a FastAPI dependency, tenancy) resolves the authenticated user, the active company, the member's role, the actor type, the auth method, MFA level and scopes in one place. Routes never hand-roll their own auth.
- **Scoped reads**: every model with a `company_id` inherits `CompanyScoped`, and a session hook (tenancy) adds the active company's filter to every ORM SELECT, UPDATE and DELETE. Cross-company work (crons, the byrå portfolio, team sync, sandbox cleanup) opts out explicitly with `unscoped(reason=...)`.
- **Explicit filtering**: repositories still filter by `company_id` in code, as defense in depth, mirroring Accounted.
- **Permission checks**: Accounted's role conditions in RLS policies become service-level checks (owner/admin-only writes, team-consultant access, viewer read-only), owned by the tenancy module.
- **Transaction context**: every transaction sets `app.user_id`, `app.company_id`, `app.actor_type` and `app.actor_label` with `SET LOCAL`, so audit and integrity triggers see the actor (`app.current_user_id()` and friends replace `auth.uid()`).

The active company comes from `user_preferences.active_company_id`, which is authoritative, as in Accounted; if it is unset, the first non-archived membership is used. `/api/v1` and MCP take the company from the request or the key, verified against membership.

## Integrations (former extensions)

Core is a complete accounting product on its own. Accounted shipped optional functionality (bank sync, Skatteverket, email, WhatsApp, commerce, the MCP server and more) as build-time extensions under `src/extensions/`. Fortknox flattens them into ordinary modules (PLAN §4.8):

- Enablement is per company, in `extension_data`, surfaced at `/settings/...` and `/extensions`. The integrations_core module provides the registry, sector routing and credential encryption.
- The boundary still holds: core packages never import an integration package, and core must work with every integration disabled ([CLAUDE.md](../CLAUDE.md) states the rule; the enforcing check and the empty-integrations CI run are not in place yet, see `docs/port/FOLLOWUPS.md`).
- Integrations react to core activity through domain events, not direct calls.
- Accounted's connector (a self-hosted instance reaching the hosted bank, Skatteverket and Peppol services with a connector key) is carried as behavior by the mcp module ([DEPLOYMENT.md](DEPLOYMENT.md#connector-subscription-instance-side)).

The project, integrations included, is licensed under AGPL-3.0-or-later; see [LICENSE](../LICENSE) and [NOTICE](../NOTICE).

## Agent surface (MCP)

The bookkeeping engine is exposed as an MCP (Model Context Protocol) server, so AI agents can operate the ledger: list and categorize transactions, draft vouchers, reconcile periods, generate reports and declarations. The server lives in `services/api/src/api/mcp/`; the tools are ported by the mcp and agent modules.

- Tool names keep Accounted's `gnubok_*` names and the `accounted_*` aliases, and API keys keep the `gnubok_sk_` prefix (PLAN §1 decision 2), because the skills, the Claude plugin, the CLI and the npm bridges reference them.
- Authentication uses scoped API keys (stored as SHA-256 hashes, rate limited per key), or OAuth 2.1 through Auth0 dynamic client registration for Claude and other connectors. The API is to serve the `.well-known` discovery documents pointing at Auth0 (the mcp and auth ports; not on this branch yet). Accounted also signs in native apps (iPhone, Android, desktop) through the system browser with the code sent back to their own reverse-domain URI scheme (RFC 8252), as public clients bound by PKCE alone, and can issue a partner client (`oauth_partner_clients`) a client secret, making it a confidential client that authenticates with HTTP Basic or in the form body on every code exchange and refresh, PKCE still required (`src/lib/auth/oauth-client-auth.ts`, auth.api.04); the auth port carries that onto Auth0.
- Posting operations are staged: an agent proposes an operation, and a human approves it before anything is committed to the journal.

## Events

`api.events.bus` (owned by the events module, wave 0; not on every branch yet) is an in-process typed bus with Accounted's event types as pydantic models (`docs/port/manifest/events.csv`). `emit()` runs synchronous handlers inside the transaction and enqueues a Dramatiq actor per asynchronous handler. Each module registers its handlers explicitly in its `handlers.py`, all imported by `api/events/registry.py`, so a handler cannot be forgotten the way Accounted's lazily initialized bus allowed.

## Repository map

| Path | Contents |
|---|---|
| `services/api/src/api/` | FastAPI app, one package per domain (bookkeeping engine, invoices, reports, tax, payroll, integrations, mcp, ...) |
| `services/api/src/api/models/` | SQLAlchemy models of Accounted's schema, and the kept SQL functions and triggers |
| `services/api/src/api/worker/` | Dramatiq broker, APScheduler cron table |
| `services/api/src/api/tests/` | pytest suites against real PostgreSQL, including integrity-trigger and parity tests |
| `services/api/migrations/` | Alembic migrations (the baseline revision is Accounted's schema) |
| `apps/web/` | TanStack Start web app; routes mirror Accounted's URLs |
| `packages/client/` | `@fortknox/client`, generated from the API's OpenAPI (`make clients`) |
| `packages/ui/` | Shared UI components and tokens |
| `.claude/` | Agent rules and the `swedish-*` domain skills carried from Accounted |
| `registry/` | Community registry entries and author profiles carried from Accounted |
| `docs/` | Deployment notes, legal-form contract, glossary, operations and security notes, the port plan and manifest |

## Testing

- API tests run on pytest against a real PostgreSQL built with `alembic upgrade head` (no mocked database), because mocking cannot prove trigger semantics. Accounted's Vitest route tests and its `*.pg.test.ts` database tests are both translated into these suites, case by case.
- Accounting, tax, report and file-format outputs have golden parity fixtures recorded from Accounted (`services/api/src/api/tests/parity/`, PLAN §6); byte-exact formats (SIE, SRU, pain.001, eSKD, AGI XML, Peppol UBL, iXBRL) must match byte for byte.
- Web component tests run on Vitest.
