---
paths:
  - "services/api/src/api/**/endpoints.py"
  - "services/api/src/api/**/schemas.py"
  - "services/api/src/api/api.py"
---

# API Route Pattern

Carried from Accounted's `.claude/rules/api-routes.md`. Accounted's `withRouteContext` is FastAPI dependencies here (`docs/port/PLAN.md` §4.2, §4.4); the names below are those targets, and a dependency that has not landed yet arrives with its owning module (tenancy, auth).

**Default: every session route depends on `RequestContext`.** It is the only path that enforces MFA (AAL2) on hosted: it authenticates the user (Auth0 JWT, or `Bearer dev:<email>` under `FORTKNOX_AUTH_MODE=dev`), resolves the active `company_id`, applies the step-up policy, and exposes `role`, `actor_type` and `scopes`. Write routes add the write-role dependency (Accounted's `requireWrite: true`); errors raised in the handler become the canonical envelope through the exception handlers. **Never decode the token or load the user by hand in a route**: that skips MFA.

```python
router = APIRouter(prefix="/resource", tags=["resource"])


@router.post("/{resource_id}/action", status_code=200)
async def resource_action(
    resource_id: UUID,
    body: ResourceActionIn,  # pydantic, in schemas.py (Accounted's Zod schema)
    ctx: RequestContext = Depends(require_write),  # omit the write gate for read-only routes
    session: AsyncSession = Depends(get_session),
) -> DataResponse[ResourceOut]:
    # Business logic lives in service.py; always filter by company_id (defense in depth
    # alongside the CompanyScoped loader criteria). Raise typed domain errors: the handler
    # maps them to the right status + canonical { error: { code, message, message_en } }.
    result = await ResourceService(session).action(ctx, resource_id, body)
    return DataResponse(data=result)
```

- Writing a table whose Accounted RLS write policy was `user_is_company_admin(...)` (`company_settings`, `companies`, `company_members`, `company_invitations`, `api_keys`, `invoice_payee_defaults`)? Gate with the admin dependency (Accounted's `requireAdmin: true`), not the write gate. A `member` passes the write gate. The admin predicate lives once in `api/companies/permissions.py`, so the route and the service cannot disagree.
- Path params are typed function arguments (`resource_id: UUID`). Paths are Accounted's minus the `/api` prefix (`/api/invoices/[id]` becomes `/invoices/{id}`); HTTP method, status codes and the response JSON shape stay Accounted's.
- Response shapes: `{ data }` for success; failures are the canonical `{ error: { code, message, message_en?, requestId? } }` envelope, raised as exceptions. Don't hand-build `{ error: 'string' }`. User-facing messages stay Swedish.
- Pydantic schemas live in the module's `schemas.py`, built on shared primitives (uuid, ISO date, account number as `str`, non-negative `Decimal` amount).
- Events: emit through `api.events.bus`. Handlers are registered explicitly at import time in each module's `handlers.py`, all imported by `api/events/registry.py` (PLAN §4.5), so there is no `ensureInitialized()` to forget.
- Opt out of the company context only when the route genuinely can't guarantee one (e.g. onboarding): then depend on the authenticated user directly so MFA is still enforced.
- API-key auth (`/v1/*`, also mounted at `/api/v1`) uses the API-key context and the v1 error envelope; every query still filters by `company_id`. The v1 surface stays byte-compatible with Accounted's OpenAPI.
- Journal entries a route creates: when the entry IS the accounting record (mark paid, mark sent under kontantmetoden, payout settle), a failed commit fails the request, otherwise AP/AR diverges from the ledger. When the entry is a side effect of the primary action (e.g. categorizing a transaction), log the failure and let the primary action succeed.
- After any endpoint or schema change run `make clients` and commit the result.

## New public capability: define an operation, don't hand-write doors

A capability a user can perform (create, update, delete, a lifecycle verb) that should be reachable by API is an **operation** (`api/operations/`, ported from Accounted's `src/lib/operations/`): one pydantic input, one output, docs, scope, risk, and a `run(ctx, input, dry_run=...)` that calls a service. From that single definition:

- v1: the route handler is generated from the operation (it registers the endpoint for openapi.json; the v1 dependencies still do auth, scope, idempotency, test keys);
- MCP: an `mcp` binding generates the tool (search-only by default, zero tools/list cost); writes stage, and approval runs the same `run()` through the pending-operation commit;
- dashboard: the session route calls the same service and maps failures to the session error envelope.

Add the op to the operations registry, then follow the operation-contract test failures (scope maps, risk tier, approval label in sv/en, op-type CHECK). The session-route-parity test fails when a new dashboard write route has no API decision: mark it covered, gap or ui-only. Operation doors run outside the dashboard's role gate: an operation writing what the dashboard gates with the admin dependency must call the company-admin check in its service. The rules belong in the service, never in a door: two copies of one capability is how Accounted's v1 came to drop fields the dashboard honoured (#3082).

## Endpoint map

Accounted's `app/api/` families, with the `/api` prefix dropped as in Fortknox. Per-family route counts in parentheses are Accounted's 2026-08-26 snapshot; `docs/port/manifest/routes.csv` has every route and its target.

- `/v1/*` (111): the public API-key REST surface. Companies (list + create), customers, invoices, suppliers, supplier-invoices, transactions (incl. `{id}/ignore` POST/DELETE: no verifikat, the locked-period escape hatch for non-business rows), journal-entries, fiscal-periods, accounts, articles, documents, dimensions, employees, salary-runs, reports (16, incl. balance-sheet/income-statement PDFs), reconciliation (11, account-keyed), imports, operations, compliance, skatteverket/vat-declarations, settings, inbox-items, voucher-gap-explanations, webhooks, webhook-deliveries, openapi.json, health
- `/bookkeeping/*` (64): accounts, account-balances, fiscal-periods, journal-entries (CRUD/reverse/correct), journal-entry-lines, accruals, voucher-gaps, voucher-sequences, no-doc-required, fix-cash-mismatch
- `/reports/*` (58): GL, TB, BS/IS (+ balansrapport/resultatrapport), AR/supplier ledger, VAT, periodisk sammanställning, SIE, INK2, NE-bilaga, KPI, audit-trail, behandlingshistorik, bokslutsbilagor, continuity, monthly, dimension-pnl, kassaflödesanalys, statement-reconciliation, full-archive, salary-journal, vacation-liability, avgifter-basis
- `/salary/*` (36): employees, payroll-config, tax-tables, KU, runs
- `/invoices/*` (28), `/supplier-invoices/*` (16): CRUD + state transitions, bulk-book, recurring, reminders, self-billed, preview-pdf, next-number; supplier side adds exists + payment-batches (betalfil)
- `/import/*` (26): bank-file, SIE (parse/execute/mappings), skattekonto-file, opening-balance, articles, customers, suppliers, documents
- `/extensions/*` (21): Accounted's extension routes. Extensions are flattened into modules (PLAN §4.8), so each former extension route lives in its module, mapped in `routes.csv`. First-party callbacks: enable-banking, cloud-backup, invoice-inbox, whatsapp-inbox, shopify, woocommerce, stripe, skatteverket, push-notifications
- `/transactions/*` (20): list/detail, categorize/uncategorize, book, ignore, match-{invoice,supplier-invoice} (+ preview), match-batch, batch-match-invoices, bulk-book, suggest-categories, attach-document, link-journal-entry, cash-account, duplicate-payment-check, refresh-exchange-rate
- `/settings/*` (19): company settings, api-keys, oauth-clients (Auth0-registered clients, PLAN §4.4), booking-templates, counterparty-templates, logo, invoice-font, peppol, signals (eu-trade, ku, rot-rut)
- `/reconciliation/*` (18): `accounts` + `accounts/{account_key}/*` (account-keyed engine, #1833: bridge, items + ignore, links, attachments, residual, signoff + reopen) and the legacy `bank/*` verbs (run, status, link, unmatched-entries, confirm-suggestions, mark-opening-balance)
- `/agent/*` (16): ask, invoke, conversations (+ reject-pending), categorize (+ outcome), memory, knowledge, skills, profile (+ verify), feedback, onboarding/stream
- `/documents/*` (12): CRUD, versions, inline, link/detach, integrity, extraction-status, verify, counts, inbox-available
- `/company/*` (10), `/team/*` (5), `/user/*` (4), `/account/*` (2): company CRUD, current, members + invites, check-org-number, migration-reset; team invite/accept/members; preferences, profile, locale, ui-state; delete, password
- `/dimensions/*` (9): CRUD, rules, tagging, import-existing
- `/pending-operations/*` (7): list/detail, bulk-commit, bulk-reject, expire
- `/mileage/*` (6), `/rot-rut/*` (6), `/webshop-orders/*` (6): trips, distance, book, export, salary-push; eligible, beslut, payout-requests, payout-file; orders + bulk-book + settings
- `/deadlines/*` (5), `/tax-deadlines/*` (2), `/tax-assessment-notices/*` (2), `/skatteverket/*` (3): deadline CRUD + status, tax-deadline generate, assessment notices, skattekonto tax-payments
- `/customers/*` (3, incl. `{id}/personal-number`), `/suppliers/*` (2), `/articles/*` (2), `/assets/*` (3), `/cash-accounts`, `/export/*` (3: articles, customers, suppliers)
- `/billing/*` (3: checkout, portal, status), `/stripe/webhook`
- `/peppol/*` (2: inbound, outbound), `/webhooks/*` (peppol/qvalia callback)
- `/receipt-hunt/run`, `/sandbox/*` (2: seed, cleanup), `/events/*` (2), `/notices/*` (2)
- `/.well-known/oauth-*` (Auth0 DCR discovery, replacing Accounted's `/api/mcp-oauth/*`), `/calendar/feed/{token}`, `/payslip/{token}/pdf`, `/storage/{path}`
- Singletons: `/audit-trail`, `/auth/heartbeat`, `/currency/rate`, `/health`, `/kpi/preferences`, `/log`, `/onboarding/state`, `/support/contact`, `/vat/validate`, `/version`, `/worklist/counts`

Accounted's cron routes (receipt-hunt, tax-deadlines, documents verify, idempotency cleanup, webhook dispatch and the rest) are not HTTP routes in Fortknox: each is an APScheduler trigger enqueueing a Dramatiq actor (PLAN §4.5, `manifest/crons.csv`).
