# ruff: noqa: E501 (the manifest's prose, verbatim)
"""Session-route parity manifest: "everything you can do in the product is doable via the API", written down (port of
src/lib/operations/session-route-parity.ts) and kept honest by tests/operations/test_session_route_parity.py.

Every dashboard (session) WRITE route of Accounted has one entry, keyed '<METHOD> <path>' as Accounted spells it: with /api, and a path
parameter as :name (a catch-all as :name*). Methods in scope: POST, PUT, PATCH, DELETE. The routes an integration declares are listed by
the path the dispatcher serves them at, e.g. 'POST /api/extensions/ext/invoice-inbox/items/:id/convert'.

Statuses:
  covered  a public machine door does the same core action. `by` lists v1 endpoints ('POST /api/v1/...') and MCP tools of TOOL_SCOPE_MAP
           ('gnubok_*'). Partial coverage counts only when the core action is the same; the gap goes in `note`.
  gap      a user capability no public door offers. P1: core monthly workflow for an API customer or agent (bookkeeping, VAT, invoicing,
           AP, bank, payroll, filing). P2: important but less frequent. P3: nice to have.
  ui-only  legitimately browser-only: auth and session, OAuth consent and BankID redirects, credential minting (privilege escalation),
           UI preferences, previews of unsaved forms, destructive owner-only resets, the in-app assistant runtime, support contact.
  machine  not a user action at all: inbound webhooks, the connector proxies, telemetry sinks and the MCP door itself.

How to update:
  - A new session write route fails the test until it has an entry. Decide: is there a public door (covered), should there be one (gap),
    or is it genuinely browser-only (ui-only) or not a user action (machine)?
  - When you close a gap (new v1 route or MCP tool), flip the entry to covered and lower GAP_CEILING by one. The test demands the exact
    count, so a new gap is visible in review too.
  - A removed route fails the test as stale: delete its entry.

Accounted's entries for routes Fortknox does not have are left out: Auth0's login, MFA and MCP OAuth (PLAN 4.4), the crons (actors, PLAN
4.5) and the subscription billing (RULINGS 17). Fortknox's own routes, for what Accounted does in a page or a server action, are in
PAGE_ROUTES."""

from collections.abc import Sequence
from typing import Literal, NotRequired, TypedDict

type ParityPriority = Literal["P1", "P2", "P3"]


class CoveredRoute(TypedDict):
  status: Literal["covered"]
  by: Sequence[str]
  note: NotRequired[str]


class GapRoute(TypedDict):
  status: Literal["gap"]
  priority: ParityPriority
  note: NotRequired[str]


class ClosedRoute(TypedDict):
  status: Literal["ui-only", "machine"]
  reason: str


type ParityEntry = CoveredRoute | GapRoute | ClosedRoute


def _covered(by: Sequence[str], note: str | None = None) -> ParityEntry:
  return {"status": "covered", "by": by, "note": note} if note else {"status": "covered", "by": by}


def _gap(priority: ParityPriority, note: str | None = None) -> ParityEntry:
  return {"status": "gap", "priority": priority, "note": note} if note else {"status": "gap", "priority": priority}


def _ui_only(reason: str) -> ParityEntry:
  return {"status": "ui-only", "reason": reason}


def _machine(reason: str) -> ParityEntry:
  return {"status": "machine", "reason": reason}


# The v1 company-scoped prefix, to keep the `by` lists readable.
_V = "/api/v1/companies/:companyId"

_AUTH = "auth, password or session management"
_PREFS = "per-user UI preference or notice state"
_PRIVILEGE = "grants access or mints credentials (privilege escalation)"
_OAUTH_CONNECT = "third-party OAuth/consent connect runs in the browser"
_ASSISTANT = "in-app assistant runtime; external agents are the API customer"
_WEBHOOK = "machine endpoint: inbound webhook"
_PAYMENT_SIGNING = "BankID signing of a bank payment: the account holder signs money out in person, no machine door signs"
_BANK_CONSENT = "BankID consent to read a bank account: the account holder gives it in person, no machine door consents"
_SIGNATORY_LINK = (
  "token route of the signatory link (/koppla/<token>): the firmatecknare gives the bank consent in person, authenticated by the link, no machine door consents"
)
_ATTEST_LINK = "token route of the attest mail's link (/attest/<token>): the attester decides in person, authenticated by the link; the same decision is POST /api/v1/.../supplier-invoices/:id/approve or /reject"
_ATTEST_LIST_LINK = "token route of the batched attest mail's list link (/attest/lista/<token>): the attester decides each invoice in person, authenticated by the link; the same decisions are POST /api/v1/.../supplier-invoices/:id/approve or /reject"
_PAYMENT_SIGNING_LINK = "token route of the payment signing link (/betala/<token>): the firmatecknare signs the payments in person with BankID, authenticated by the link, no machine door signs"
_SIGNING_CEREMONY = "BankID signing of a document: the signer signs in person, by the link (/signera/<token>) or as the member named; agents and API clients request, chase and read, no machine door signs"
_PREVIEW = "preview/parse helper for an unsaved form or import wizard; the API takes structured input"
_EXT_SYNC = "webshop/payment integration sync is cron-driven; \"Synka nu\" has no door of its own (gnubok_backfill_feed refetches from a named day, which moves the cursor)"
_EXT_SYNC_SWITCH = "switch the nightly sync of a webshop/payment integration on or off; no door"
_COLLECTIONS_AGREEMENT = "entering or ending the company's agreement with a collection provider: a person consents, accepts and signs"
_CONSENT = "a person accepts the terms or gives or withdraws consent in person (terms, analytics, the company's data choices); an agent or API key never decides what may be done with the data"
_STOCK_COUNT_SIGNATURE = "the inventeringslista is signed på heder och samvete (LIV 2 §) by a person, by hand or with their own BankID; agents prepare and book it, no machine door signs"

SESSION_ROUTE_PARITY: dict[str, ParityEntry] = {
  # Auth, account, user preferences
  "POST /api/account/delete": _ui_only("destructive owner-only account erasure (GDPR), confirmed in the browser"),
  "POST /api/account/email": _ui_only(_AUTH),
  "POST /api/account/password": _ui_only(_AUTH),
  "POST /api/auth/email-hook": _machine("machine endpoint: Supabase auth email hook"),
  "POST /api/auth/heartbeat": _ui_only(_AUTH),
  "POST /api/auth/logout": _ui_only(_AUTH),
  "POST /api/auth/mfa/unenroll": _ui_only(_AUTH),
  "POST /api/auth/password-reset": _ui_only(_AUTH),
  "POST /api/auth/signup": _ui_only(_AUTH),
  "POST /api/user/locale": _ui_only(_PREFS),
  "POST /api/user/profile": _ui_only("per-user profile (name) of the logged-in person"),
  "POST /api/user/ui-state": _ui_only(_PREFS),
  "PATCH /api/user/preferences": _ui_only(_PREFS),
  "PUT /api/user/analytics-consent": _ui_only(_CONSENT),
  "POST /api/legal/accept": _ui_only(_CONSENT),
  "PATCH /api/settings/data-sharing": _ui_only(_CONSENT),
  "POST /api/notices/dismiss": _ui_only(_PREFS),
  "PUT /api/kpi/preferences": _ui_only(_PREFS),
  "PATCH /api/onboarding/state": _ui_only("onboarding wizard UI state"),
  "POST /api/onboarding/books/exit": _ui_only("onboarding wizard UI state (first-session gate cookie)"),
  "POST /api/sandbox/seed": _ui_only("sandbox demo seeding"),
  "POST /api/support/contact": _ui_only("support contact form"),
  "POST /api/support/ask": _ui_only(
    "the AI assistant in the support dialog: it answers a person in the app and writes nothing but its own conversation; a connected agent reads the same ledger through its own tools"
  ),
  "POST /api/log": _machine("machine endpoint: unauthenticated client telemetry sink"),
  # Company formation (lib/formation): a user-level draft before the company
  # exists, so there is no company-scoped v1 or MCP door to put it behind.
  "POST /api/formation": _ui_only("company formation draft before any company exists; v1 and MCP doors are company-scoped"),
  "PUT /api/formation/:id": _ui_only("company formation draft before any company exists; v1 and MCP doors are company-scoped"),
  "POST /api/formation/:id/submitted": _ui_only("the founder marks the verksamt.se filing as sent in, before the company exists"),
  "POST /api/formation/:id/setup": _ui_only("one approval that creates the company from the formation; it becomes the company door's first write"),
  # Credentials, OAuth, membership (privilege)
  "POST /api/settings/api-keys": _ui_only(_PRIVILEGE),
  "PATCH /api/settings/api-keys/:id": _ui_only(_PRIVILEGE),
  "DELETE /api/settings/api-keys/:id": _ui_only(_PRIVILEGE),
  "POST /api/settings/oauth-clients": _ui_only(_PRIVILEGE),
  "DELETE /api/settings/oauth-clients/:id": _ui_only(_PRIVILEGE),
  "POST /api/calendar/feed": _ui_only("mints a secret calendar feed URL (credential)"),
  "PUT /api/calendar/feed": _ui_only("calendar feed subscription settings for the secret feed URL"),
  "DELETE /api/calendar/feed": _ui_only("revokes the secret calendar feed URL (credential)"),
  "POST /api/company/members/invite": _ui_only(_PRIVILEGE),
  "POST /api/company/members/invite/:id": _ui_only(_PRIVILEGE),
  "PATCH /api/company/members/invite/:id": _ui_only(_PRIVILEGE),
  "DELETE /api/company/members/invite/:id": _ui_only(_PRIVILEGE),
  "PATCH /api/company/members/:id": _ui_only(_PRIVILEGE),
  "DELETE /api/company/members/:id": _ui_only(_PRIVILEGE),
  "POST /api/team/invite": _ui_only(_PRIVILEGE),
  "POST /api/team/invite/:id": _ui_only(_PRIVILEGE),
  "DELETE /api/team/invite/:id": _ui_only(_PRIVILEGE),
  "POST /api/team/accept": _ui_only("invite acceptance by the invited person"),
  "PATCH /api/team/members/:id": _ui_only(_PRIVILEGE),
  "DELETE /api/team/members/:id": _ui_only(_PRIVILEGE),
  "POST /api/clients/signup-access": _ui_only("byrå signup allowlist (access control)"),
  "PATCH /api/clients/signup-access": _ui_only("byrå signup mode (access control)"),
  "DELETE /api/clients/signup-access": _ui_only("byrå signup allowlist (access control)"),
  # Company and byrå
  "PATCH /api/company/current": _ui_only("switches the browser session's active company; the API addresses companies per request"),
  "POST /api/company/switch": _ui_only("switches the browser session's active company; the API addresses companies per request"),
  "POST /api/company/:id/delete": _ui_only("destructive owner-only company archive"),
  "POST /api/company/:id/migration-reset": _ui_only("destructive owner-only migration reset"),
  "POST /api/company/check-org-number": _ui_only(
    "read-only onboarding check for a company the user already has, a POST so the org number stays out of the URL"
  ),
  "PATCH /api/byra/brand": _gap("P3", "byrå brand profile"),
  "PUT /api/clients/:companyId/client-number": _gap(
    "P3",
    "the byrå's own customer number for a client; read on GET /api/v1/portfolio/overview and gnubok_client_overview (client_number), not writable there yet",
  ),
  "POST /api/byra/brand/logo": _gap("P3", "byrå brand logo"),
  "DELETE /api/byra/brand/logo": _gap("P3", "byrå brand logo"),
  # The byrå's recurring tasks per client (#4152, the machine doors #4166): the writes per client
  # company; the week across the clients is GET /api/v1/byra/tasks and gnubok_list_byra_tasks.
  "POST /api/byra/tasks/rules": _covered([f"POST {_V}/byra-tasks", "gnubok_create_byra_task"], "one client per call; the dashboard takes several at once"),
  "PATCH /api/byra/tasks/rules/:id": _covered([f"PATCH {_V}/byra-tasks/:id", "gnubok_update_byra_task"]),
  "DELETE /api/byra/tasks/rules/:id": _covered([f"DELETE {_V}/byra-tasks/:id", "gnubok_remove_byra_task"]),
  "PUT /api/byra/tasks/rules/:id/done/:date": _covered([f"POST {_V}/byra-tasks/:id/complete", "gnubok_complete_byra_task"]),
  "DELETE /api/byra/tasks/rules/:id/done/:date": _covered([f"POST {_V}/byra-tasks/:id/complete", "gnubok_complete_byra_task"], "is_completed false"),
  # Settings
  "PUT /api/settings": _covered(
    [
      f"PATCH {_V}/settings",
      f"PATCH {_V}/settings/tax-profile",
      f"PATCH {_V}/settings/bookkeeping-lock",
      "gnubok_update_company_settings",
      "gnubok_update_company_tax_profile",
      "gnubok_update_bookkeeping_lock",
    ],
    "entity_type and org_number are fixed; payroll fields via PATCH /salary/settings",
  ),
  "POST /api/settings/registered-office/from-register": _covered(
    [f"PATCH {_V}/settings", "gnubok_update_company_settings"],
    "a door stores the säte it is given (registered_office); asking the register for a missing one has no door",
  ),
  "POST /api/settings/logo": _gap("P3", "invoice logo upload"),
  "DELETE /api/settings/logo": _gap("P3"),
  "POST /api/settings/invoice-font": _gap("P3", "invoice font upload"),
  "DELETE /api/settings/invoice-font": _gap("P3"),
  "POST /api/settings/booking-templates": _gap("P3", "booking templates (konteringsmallar)"),
  "DELETE /api/settings/booking-templates": _gap("P3"),
  "PUT /api/settings/booking-templates/:id": _gap("P3"),
  "POST /api/settings/booking-templates/:id/hide": _ui_only(_PREFS),
  "DELETE /api/settings/booking-templates/:id/hide": _ui_only(_PREFS),
  "POST /api/settings/booking-templates/:id/touch": _ui_only("usage counter for the template picker"),
  "POST /api/settings/booking-templates/import": _gap("P3", "import templates exported from another company"),
  "PATCH /api/settings/counterparty-templates": _covered(["gnubok_rename_counterparty_template"]),
  "DELETE /api/settings/counterparty-templates": _covered(
    ["gnubok_update_counterparty_template"], "the soft delete reads as paused (the table's mode trigger): mode paused is the same act"
  ),
  "PUT /api/settings/skattekonto-account": _covered(
    [f"PATCH {_V}/settings/skattekonto-account"], "no MCP tool yet: a staged write needs its own pending type (issue #50)"
  ),
  "POST /api/settings/skattekonto-account/transfer-draft": _covered(
    [f"POST {_V}/journal-entries", "gnubok_create_voucher"],
    "the route drafts one two-line verifikat; a door books the same two lines as a generic voucher, with the amount from the account change answer (left_on_previous)",
  ),
  "POST /api/settings/peppol": _covered([f"POST {_V}/peppol/registration", "gnubok_register_peppol_participant"]),
  "DELETE /api/settings/peppol": _gap("P3", "Peppol deregistration"),
  "POST /api/settings/peppol/access": _covered([f"POST {_V}/peppol/access-request", "gnubok_request_peppol_access"]),
  # Påminnelser och inkasso: the company's agreement with a third-party
  # provider is entered and ended by a person, never by an agent (build spec
  # rule 4: approvals that carry a human attestation are web-only).
  "POST /api/settings/collections/consent": _ui_only(_COLLECTIONS_AGREEMENT),
  "POST /api/settings/collections/onboarding": _ui_only(_COLLECTIONS_AGREEMENT),
  "POST /api/settings/collections/terms": _ui_only(_COLLECTIONS_AGREEMENT),
  "POST /api/settings/collections/signature": _ui_only(_COLLECTIONS_AGREEMENT),
  "POST /api/settings/collections/cancel": _ui_only(_COLLECTIONS_AGREEMENT),
  "POST /api/settings/collections/disconnect": _ui_only(_COLLECTIONS_AGREEMENT),
  "POST /api/settings/collections/refresh": _ui_only("status refresh button; the sync cron polls the same status every ten minutes"),
  "PATCH /api/settings/collections": _gap(
    "P3", "the rules for handing invoices over to collection, and the booking accounts and automatic booking of what the provider collects"
  ),
  "POST /api/extensions/:sector/:slug/data": _ui_only("internal extension key-value state"),
  "DELETE /api/extensions/:sector/:slug/data": _ui_only("internal extension key-value state"),
  "PATCH /api/rules/:id": _covered(["gnubok_update_counterparty_template"]),
  # Hard blocks (accounted#130): what no key, agent, grant or bulk path may
  # book without a person's review. A key that could lift one would lift its
  # own limit, so an owner or admin sets and archives them in the browser.
  "POST /api/rules/blocks": _ui_only("a hard block decides what agents may never book without a person; an owner or admin sets it in the browser"),
  "DELETE /api/rules/blocks/:ruleId": _ui_only("archiving a hard block widens what agents may book; an owner or admin lifts it in the browser"),
  # Chart of accounts
  "POST /api/bookkeeping/accounts": _covered([f"POST {_V}/accounts", "gnubok_create_account"]),
  "PUT /api/bookkeeping/accounts/:number": _covered([f"PATCH {_V}/accounts/:number", "gnubok_update_account"]),
  "DELETE /api/bookkeeping/accounts/:number": _covered([f"DELETE {_V}/accounts/:number", "gnubok_delete_account"]),
  "POST /api/bookkeeping/accounts/activate": _covered([f"POST {_V}/accounts/activate", "gnubok_activate_accounts"]),
  "POST /api/bookkeeping/accounts/deactivate": _covered([f"POST {_V}/accounts/deactivate", "gnubok_deactivate_accounts"]),
  "POST /api/bookkeeping/accounts/oss-countries": _covered([f"POST {_V}/accounts/oss-countries", "gnubok_set_oss_account_countries"]),
  "POST /api/bookkeeping/accounts/prune": _gap("P3", "bulk-delete unused accounts; DELETE /accounts/:number does it one at a time"),
  # Journal entries (verifikat)
  "POST /api/bookkeeping/journal-entries": _covered(
    [f"POST {_V}/journal-entries", "gnubok_create_voucher", f"POST {_V}/vat/settlement", "gnubok_book_vat_settlement"]
  ),
  "PATCH /api/bookkeeping/journal-entries/:id": _covered([f"PATCH {_V}/journal-entries/:id"]),
  "DELETE /api/bookkeeping/journal-entries/:id": _covered([f"DELETE {_V}/journal-entries/:id", "gnubok_cancel_draft_entry"]),
  "POST /api/bookkeeping/journal-entries/:id/commit": _covered([f"POST {_V}/journal-entries/:id/commit"]),
  "POST /api/bookkeeping/journal-entries/:id/correct": _covered([f"POST {_V}/journal-entries/:id/correct", "gnubok_correct_entry"]),
  "POST /api/bookkeeping/journal-entries/:id/reverse": _covered([f"POST {_V}/journal-entries/:id/reverse", "gnubok_reverse_journal_entry"]),
  "POST /api/bookkeeping/journal-entries/:id/correct-metadata": _covered([f"POST {_V}/journal-entries/:id/correct-metadata", "gnubok_correct_entry_metadata"]),
  "POST /api/bookkeeping/journal-entries/:id/strike-lines": _covered([f"POST {_V}/journal-entries/:id/strike-lines", "gnubok_correct_entry_lines"]),
  "POST /api/bookkeeping/accruals": _covered([f"POST {_V}/accrual-schedules", "gnubok_create_accrual_schedule"]),
  "PATCH /api/bookkeeping/accruals/:id": _covered([f"POST {_V}/accrual-schedules/:id/replan", "gnubok_replan_accrual_schedule"]),
  "POST /api/bookkeeping/accruals/:id/cancel": _covered([f"POST {_V}/accrual-schedules/:id/cancel", "gnubok_cancel_accrual_schedule"]),
  "POST /api/bookkeeping/journal-entries/:id/recordate": _covered([f"POST {_V}/journal-entries/:id/redate", "gnubok_redate_entry"]),
  "PATCH /api/bookkeeping/journal-entries/:id/notes": _covered([f"PATCH {_V}/journal-entries/:id/notes", "gnubok_set_voucher_note"]),
  "POST /api/bookkeeping/journal-entries/:id/no-document-required": _covered(
    [f"POST {_V}/journal-entries/:id/no-document-required", "gnubok_mark_no_document_required"],
    "the tool takes journal_entry_ids: one verifikat is a batch of one",
  ),
  "DELETE /api/bookkeeping/journal-entries/:id/no-document-required": _covered([f"DELETE {_V}/journal-entries/:id/no-document-required"]),
  "POST /api/bookkeeping/no-doc-required/batch": _covered([f"POST {_V}/journal-entries/no-document-required", "gnubok_mark_no_document_required"]),
  "POST /api/bookkeeping/no-doc-required/bulk-missing": _covered(
    [f"POST {_V}/journal-entries/no-document-required", "gnubok_mark_no_document_required"],
    "the same mark (markEntriesNoDocRequired) by journal_entry_ids, up to 500 a call, from gnubok_list_verifikat_without_documents; choosing by filter on the server is the dashboard only",
  ),
  "POST /api/bookkeeping/journal-entry-lines/:lineId/retag": _covered([f"POST {_V}/dimensions/retag", "gnubok_tag_journal_lines"]),
  "POST /api/bookkeeping/voucher-gaps": _covered([f"POST {_V}/voucher-gap-explanations", "gnubok_explain_voucher_gap"]),
  # Pågående arbeten (K3 kapitel 23), behind NEXT_PUBLIC_CONTRACT_REVENUE_ENABLED: dashboard first.
  "PUT /api/bookkeeping/contract-revenue": _gap("P3", "choose the method and the pinned adjustment account for pågående arbeten"),
  "DELETE /api/bookkeeping/contract-revenue": _gap("P3", "stop using pågående arbeten, releasing an adjustment account no register verifikat touched"),
  "POST /api/bookkeeping/contract-revenue/contracts": _gap("P3", "add a pågående uppdrag with its figures on a balansdag"),
  "PUT /api/bookkeeping/contract-revenue/contracts/:id": _gap("P3", "state a pågående uppdrag's figures anew"),
  "DELETE /api/bookkeeping/contract-revenue/contracts/:id": _gap("P3", "remove a pågående uppdrag"),
  "POST /api/bookkeeping/contract-revenue/year": _gap("P3", "book the year's change in pågående arbeten on balansdagen"),
  # Accruals (periodiseringar)
  "POST /api/bookkeeping/fiscal-periods/:id/accruals": _covered(
    ["gnubok_propose_accruals", "gnubok_create_voucher", f"POST {_V}/journal-entries"],
    "proposal is read-only and an MCP tool only; posting goes through a generic voucher on either door",
  ),
  "POST /api/bookkeeping/accruals/:id/dissolve": _gap("P3", "dissolve an accrual schedule early"),
  "POST /api/bookkeeping/accruals/post-due": _gap("P3", "manual trigger of the daily accrual run (list via gnubok_list_accrual_schedules)"),
  "POST /api/bookkeeping/finance-leases": _gap(
    "P3", "register a finansiellt leasingavtal (K3 kapitel 20, behind NEXT_PUBLIC_FINANCE_LEASE_ENABLED), dashboard first"
  ),
  "POST /api/bookkeeping/finance-leases/book": _gap("P3", "book the year of the finansiella leasingavtal (start and year-end adjustment), dashboard first"),
  "POST /api/bookkeeping/tax-loss-carryforwards": _covered([f"POST {_V}/tax-loss-carryforwards", "gnubok_save_tax_loss_carryforward"]),
  # The year-end stock count (inventeringslista, LIV 1955:257), behind BOLAGET_COMPANY_IDS.
  "POST /api/bookkeeping/inventory-counts": _covered(["gnubok_save_inventory_count"], "served while BOLAGET_COMPANY_IDS is set"),
  "PUT /api/bookkeeping/inventory-counts/:id": _covered(["gnubok_save_inventory_count"], "served while BOLAGET_COMPANY_IDS is set"),
  "DELETE /api/bookkeeping/inventory-counts/:id": _gap("P3", "delete a draft stock count; a signed count is kept"),
  "POST /api/bookkeeping/inventory-counts/:id/sign": _ui_only(_STOCK_COUNT_SIGNATURE),
  "POST /api/bookkeeping/inventory-counts/:id/bankid": _ui_only(_STOCK_COUNT_SIGNATURE),
  "POST /api/bookkeeping/inventory-counts/:id/book": _covered(["gnubok_book_inventory_count"], "served while BOLAGET_COMPANY_IDS is set"),
  # Fiscal periods, year-end, årsredovisning
  "POST /api/bookkeeping/fiscal-periods": _covered([f"POST {_V}/fiscal-periods", "gnubok_create_fiscal_period"]),
  "PATCH /api/bookkeeping/fiscal-periods/:id": _covered([f"PATCH {_V}/fiscal-periods/:id", "gnubok_update_fiscal_period"]),
  "DELETE /api/bookkeeping/fiscal-periods/:id": _covered([f"DELETE {_V}/fiscal-periods/:id", "gnubok_delete_fiscal_period"]),
  "POST /api/bookkeeping/fiscal-periods/:id/lock": _covered([f"POST {_V}/fiscal-periods/:id/lock", "gnubok_lock_period"]),
  "POST /api/bookkeeping/fiscal-periods/:id/unlock": _covered([f"POST {_V}/fiscal-periods/:id/unlock", "gnubok_unlock_period"]),
  "POST /api/bookkeeping/fiscal-periods/:id/year-end": _covered([f"POST {_V}/fiscal-periods/:id/year-end", "gnubok_run_year_end"]),
  "POST /api/bookkeeping/fiscal-periods/:id/close-external": _covered([f"POST {_V}/fiscal-periods/:id/close-external", "gnubok_close_fiscal_period_external"]),
  "POST /api/bookkeeping/fiscal-periods/:id/reopen-external": _covered(
    [f"POST {_V}/fiscal-periods/:id/reopen-external", "gnubok_reopen_fiscal_period_external"]
  ),
  "POST /api/bookkeeping/fiscal-periods/:id/reset": _ui_only("destructive owner-only fiscal year reset"),
  "POST /api/bookkeeping/currency-revaluation/monthly": _gap(
    "P2",
    "month-end currency revaluation with its next-day storno (#523), a monthly close step where the company has switched it on; v1 and MCP revalue the balansdag only",
  ),
  "POST /api/bookkeeping/fiscal-periods/:id/reopen": _ui_only(
    "owner-only reopen of a year closed with a bokslut, on the owner's typed statement that the årsredovisning was not signed, adopted or filed"
  ),
  "POST /api/bookkeeping/fiscal-periods/:id/opening-balance-review": _covered(
    ["gnubok_acknowledge_opening_balance_review"],
    "staged; a person approves the agent's confirmation (crm#1967)",
  ),
  "POST /api/bookkeeping/fiscal-periods/:id/opening-balance-review/sie-file": _covered(
    [f"POST {_V}/fiscal-periods/:id/opening-balances/manual", "gnubok_set_opening_balances_manual"],
    "the API takes lines; reading them from the SIE import manifest stays UI-only",
  ),
  "POST /api/bookkeeping/fiscal-periods/:id/depreciation": _covered(["gnubok_post_annual_depreciation"]),
  "PUT /api/bookkeeping/fiscal-periods/:id/depreciation": _gap("P3", "save skattemässig (tax) depreciation choice"),
  "POST /api/bookkeeping/fiscal-periods/:id/bokslutsdispositioner": _covered(
    ["gnubok_propose_dispositioner", "gnubok_create_voucher", f"POST {_V}/journal-entries"],
    "proposal is read-only and an MCP tool only; posting goes through a generic voucher on either door",
  ),
  "PUT /api/bookkeeping/fiscal-periods/:id/bokslutsdispositioner": _gap("P3", "save dispositioner adjustments"),
  "POST /api/bookkeeping/k3-transition": _covered([f"POST {_V}/k3-transition", "gnubok_start_k3_transition"]),
  "PATCH /api/bookkeeping/k3-transition": _covered([f"PATCH {_V}/k3-transition", "gnubok_update_k3_transition"]),
  "DELETE /api/bookkeeping/k3-transition": _covered([f"DELETE {_V}/k3-transition", "gnubok_delete_k3_transition"]),
  "POST /api/bookkeeping/k3-transition/preview": _covered([f"POST {_V}/k3-transition/commit", "gnubok_commit_k3_transition"], "the commit operation's dry run"),
  "POST /api/bookkeeping/k3-transition/commit": _covered([f"POST {_V}/k3-transition/commit", "gnubok_commit_k3_transition"]),
  "PUT /api/assets/:id/transition-split": _covered([f"PUT {_V}/assets/:id/transition-split", "gnubok_split_asset_at_k3_transition"]),
  "PUT /api/assets/:id/tax-plan": _covered([f"PUT {_V}/assets/:id/tax-plan", "gnubok_set_asset_tax_plan"]),
  "PATCH /api/company/accounting-policies": _covered([f"PATCH {_V}/accounting-policies", "gnubok_set_development_model"]),
  "PUT /api/bookkeeping/fiscal-periods/:id/deferred-tax": _covered([f"PUT {_V}/fiscal-periods/:id/deferred-tax", "gnubok_set_deferred_tax_inputs"]),
  "PATCH /api/bookkeeping/fiscal-periods/:id/bokslut-checklist": _gap("P3", "tick a bokslut checklist item"),
  "PATCH /api/bookkeeping/fiscal-periods/:id/forenklat-arsbokslut": _gap(
    "P3", "förenklat årsbokslut eligibility confirmation, notes and signatories; v1 and MCP read them (reports.forenklat-arsbokslut)"
  ),
  "PATCH /api/bookkeeping/fiscal-periods/:id/arsredovisning/compliance": _covered(
    [f"PATCH {_V}/fiscal-periods/:id/arsredovisning/compliance", "gnubok_update_arsredovisning_compliance"]
  ),
  "POST /api/bookkeeping/fiscal-periods/:id/arsredovisning/narrative": _covered(
    [f"POST {_V}/fiscal-periods/:id/arsredovisning/narrative", "gnubok_update_arsredovisning_narrative"]
  ),
  "POST /api/bookkeeping/fiscal-periods/:id/arsredovisning/versions": _covered(
    [f"POST {_V}/fiscal-periods/:id/arsredovisning/versions", "gnubok_create_arsredovisning_version"]
  ),
  "POST /api/bookkeeping/fiscal-periods/:id/arsredovisning/versions/:versionId/signing-request": _covered(
    [f"POST {_V}/fiscal-periods/:id/arsredovisning/versions/:versionId/signing-request", "gnubok_request_arsredovisning_signatures"],
    "the board signs in person with BankID; agents and API clients send the version",
  ),
  "POST /api/bookkeeping/fiscal-periods/:id/arsredovisning/signatures": _covered(
    [f"POST {_V}/fiscal-periods/:id/arsredovisning/signatures", "gnubok_add_arsredovisning_signature"]
  ),
  "PATCH /api/bookkeeping/fiscal-periods/:id/arsredovisning/signatures/:signatureId": _covered(
    [f"PATCH {_V}/fiscal-periods/:id/arsredovisning/signatures/:signatureId"], "v1 only: an agent never attests that a person signed"
  ),
  "DELETE /api/bookkeeping/fiscal-periods/:id/arsredovisning/signatures/:signatureId": _covered(
    [f"DELETE {_V}/fiscal-periods/:id/arsredovisning/signatures/:signatureId"]
  ),
  "POST /api/bookkeeping/fiscal-periods/:id/arsredovisning/signatures/from-roles": _covered(
    [f"POST {_V}/fiscal-periods/:id/arsredovisning/signatures", "gnubok_add_arsredovisning_signature"],
    "the board and VD from Styrelse och firmateckning, added one by one through the same roster rules",
  ),
  # Bolaget registers (lib/operations/bolaget.ts).
  "POST /api/bolaget/share-register/events": _covered([f"POST {_V}/share-register/events", "gnubok_register_share_event"]),
  # Taking the register into use: the same step as an entry sent with completes_setup.
  "POST /api/bolaget/share-register/setup": _covered([f"POST {_V}/share-register/events", "gnubok_register_share_event"]),
  "POST /api/bolaget/share-classes": _covered([f"POST {_V}/share-classes", "gnubok_create_share_class"]),
  "PATCH /api/bolaget/share-classes/:id": _covered([f"PATCH {_V}/share-classes/:id", "gnubok_update_share_class"]),
  "POST /api/bolaget/roles": _covered([f"POST {_V}/company-roles", "gnubok_add_company_role"]),
  "POST /api/bolaget/roles/:id/end": _covered([f"POST {_V}/company-roles/:id/end", "gnubok_end_company_role"]),
  "POST /api/bolaget/signatory-rules": _covered([f"POST {_V}/signatory-rules", "gnubok_set_signatory_rule"]),
  "POST /api/bolaget/beneficial-owners/assessments": _covered([f"POST {_V}/beneficial-owners/assessments", "gnubok_confirm_beneficial_owners"]),
  "PATCH /api/bolaget/people/:partyId": _ui_only(
    "a holder's name, personnummer and postal address for the aktiebok (ABL 5:5): collected and corrected in the app only, never through an API key or an agent",
  ),
  "PATCH /api/bolaget/settings": _ui_only(
    "the avstämningsbolag status, stated once in the app: the central securities depository then keeps the aktiebok and this register takes no entries",
  ),
  # Bolaget capital events (lib/operations/bolaget-capital.ts).
  "POST /api/bolaget/capital/dividends": _covered([f"POST {_V}/dividends", "gnubok_create_dividend"]),
  "POST /api/bolaget/capital/dividends/:id/book": _covered([f"POST {_V}/dividends/:id/book", "gnubok_book_dividend"]),
  "POST /api/bolaget/capital/dividends/:id/pay": _covered([f"POST {_V}/dividends/:id/pay", "gnubok_pay_dividend"]),
  "POST /api/bolaget/capital/dividends/:id/cancel": _ui_only(
    "withdraws a dividend the person recorded by mistake before anything is booked; an agent stages a new decision instead",
  ),
  "POST /api/bolaget/capital/dividends/ledger": _ui_only(
    "the one-time \"who received\" step for a dividend booked before the aktiebok existed: the recipients are people whose personnummer is collected in the app only",
  ),
  "PUT /api/bolaget/capital/ku31/:year": _ui_only(
    "the fåmansföretag answer (KU31 field 061 or 062) a person confirms for the year, and the KU31 contact person",
  ),
  "POST /api/bolaget/capital/contributions": _covered([f"POST {_V}/shareholder-contributions", "gnubok_create_shareholder_contribution"]),
  "POST /api/bolaget/capital/changes": _covered([f"POST {_V}/capital-changes", "gnubok_create_capital_change"]),
  "POST /api/bolaget/capital/changes/:id/book": _covered([f"POST {_V}/capital-changes/:id/book", "gnubok_book_capital_change"]),
  # Bolaget owner tax: K10 underlag, owner loans, KU20 (lib/operations/bolaget-owner-tax.ts).
  "PUT /api/bolaget/owner-tax/k10/:year/owners/:partyId": _covered([f"PUT {_V}/k10/:year/owners/:partyId", "gnubok_set_k10_owner_inputs"]),
  "POST /api/bolaget/owner-tax/loans": _covered([f"POST {_V}/owner-loans", "gnubok_create_owner_loan"]),
  "PATCH /api/bolaget/owner-tax/loans/:id": _covered([f"PATCH {_V}/owner-loans/:id", "gnubok_update_owner_loan"]),
  "POST /api/bolaget/owner-tax/loans/:id/interest": _covered([f"POST {_V}/owner-loans/:id/interest", "gnubok_set_owner_loan_interest"]),
  # Bolaget meetings and minutes (lib/operations/corporate-meetings.ts).
  "POST /api/bolaget/meetings": _covered([f"POST {_V}/corporate-meetings", "gnubok_create_corporate_meeting"]),
  "PATCH /api/bolaget/meetings/:id": _covered([f"PATCH {_V}/corporate-meetings/:id", "gnubok_update_corporate_meeting"]),
  "DELETE /api/bolaget/meetings/:id": _ui_only("deleting a draft meeting is a person's call in the app; held and signed minutes are never deleted"),
  "POST /api/bolaget/meetings/:id/decisions": _covered([f"POST {_V}/corporate-meetings/:id/decisions", "gnubok_record_corporate_decision"]),
  "DELETE /api/bolaget/meetings/:id/decisions/:decisionId": _ui_only(
    "removing a paragraph from unsigned minutes in the app; an agent changes it or records it as bordlagd through POST /corporate-meetings/{id}/decisions",
  ),
  "POST /api/bolaget/meetings/:id/hold": _covered([f"POST {_V}/corporate-meetings/:id/hold", "gnubok_hold_corporate_meeting"]),
  "POST /api/bolaget/meetings/:id/sign": _ui_only(
    "a person attests that the minutes were signed on paper and uploads the signed copy; an agent never attests a signature",
  ),
  "POST /api/bolaget/meetings/:id/bankid": _ui_only(
    "sending the minutes for BankID signing: each signer signs in person (the machine door for any archived PDF is POST /signing-requests)",
  ),
  "POST /api/bookkeeping/proposal-preview": _ui_only(
    "preview of an unsaved booking proposal (read-only, POST for its body); agents get the same lines from the categorize dry run"
  ),
  # Budgets (accounted#134)
  "POST /api/budgets": _covered([f"POST {_V}/budgets", "gnubok_create_budget"]),
  "PATCH /api/budgets/:id": _covered([f"PATCH {_V}/budgets/:id", "gnubok_update_budget"]),
  "DELETE /api/budgets/:id": _covered([f"DELETE {_V}/budgets/:id", "gnubok_delete_budget"]),
  "POST /api/budgets/:id/lines": _covered([f"POST {_V}/budgets/:id/lines", "gnubok_upsert_budget_lines"]),
  "POST /api/budgets/:id/spread": _covered([f"POST {_V}/budgets/:id/spread", "gnubok_spread_budget"]),
  "POST /api/budgets/:id/copy-actuals": _covered([f"POST {_V}/budgets/:id/copy-actuals", "gnubok_copy_actuals_to_budget"]),
  "POST /api/budgets/:id/import": _covered(
    [f"POST {_V}/budgets/:id/import"], "v1 only: the file would be the staged params; an agent writes cells with gnubok_upsert_budget_lines"
  ),
  "POST /api/budgets/:id/import/preview": _covered([f"POST {_V}/budgets/:id/import"], "the v1 import's dry run"),
  # Dimensions
  "POST /api/dimensions": _covered([f"POST {_V}/dimensions", "gnubok_create_dimension"]),
  "PATCH /api/dimensions/:id": _covered([f"PATCH {_V}/dimensions/:id", "gnubok_update_dimension"]),
  "DELETE /api/dimensions/:id": _covered([f"DELETE {_V}/dimensions/:id", "gnubok_delete_dimension"]),
  "POST /api/dimensions/:id/values": _covered([f"POST {_V}/dimensions/:id/values", "gnubok_create_dimension_value"]),
  "PATCH /api/dimensions/:id/values/:valueId": _covered([f"PATCH {_V}/dimensions/:id/values/:valueId"]),
  "DELETE /api/dimensions/:id/values/:valueId": _covered([f"DELETE {_V}/dimensions/:id/values/:valueId"]),
  "POST /api/dimensions/rules": _covered([f"POST {_V}/dimensions/rules", "gnubok_create_dimension_rule"]),
  "PATCH /api/dimensions/rules/:id": _covered([f"PATCH {_V}/dimensions/rules/:id", "gnubok_update_dimension_rule"]),
  "DELETE /api/dimensions/rules/:id": _covered([f"DELETE {_V}/dimensions/rules/:id", "gnubok_delete_dimension_rule"]),
  "POST /api/dimensions/import-existing": _covered(
    [f"PATCH {_V}/settings", "gnubok_update_company_settings"],
    "runs when dimensions_enabled turns on (lib/company/settings-service.ts); turning it off and on again re-runs it",
  ),
  "POST /api/dimensions/tagging/apply": _covered([f"POST {_V}/dimensions/retag", "gnubok_tag_journal_lines"]),
  # Bank transactions
  "POST /api/transactions": _covered([f"POST {_V}/transactions/ingest", "gnubok_create_transactions"]),
  "PATCH /api/transactions/:id": _covered([f"PATCH {_V}/transactions/:id"]),
  "DELETE /api/transactions/:id": _covered([f"DELETE {_V}/transactions/:id"]),
  "PATCH /api/transactions/:id/cash-account": _covered([f"PATCH {_V}/transactions/:id"], "the account_number field"),
  "POST /api/transactions/:id/book": _covered(
    [f"POST {_V}/transactions/bulk-book", "gnubok_bulk_book_transactions"], "book one transaction with explicit lines as a batch of one"
  ),
  "POST /api/transactions/:id/categorize": _covered([f"POST {_V}/transactions/:id/categorize", "gnubok_categorize_transaction"]),
  "POST /api/transactions/:id/uncategorize": _covered([f"POST {_V}/transactions/:id/uncategorize", "gnubok_uncategorize_transaction"]),
  "POST /api/transactions/:id/ignore": _covered([f"POST {_V}/transactions/:id/ignore", "gnubok_ignore_transaction"]),
  "DELETE /api/transactions/:id/ignore": _covered(
    [f"DELETE {_V}/transactions/:id/ignore", "gnubok_ignore_transaction"], "the tool restores with restore: true"
  ),
  "POST /api/transactions/:id/attach-document": _covered([f"POST {_V}/transactions/:id/attach-document", "gnubok_attach_document_to_transaction"]),
  "DELETE /api/transactions/:id/attach-document": _covered([f"POST {_V}/transactions/:id/detach-document", "gnubok_detach_document_from_transaction"]),
  "POST /api/transactions/:id/link-journal-entry": _covered([f"POST {_V}/transactions/:id/link-journal-entry", "gnubok_link_transaction_to_journal_entry"]),
  "POST /api/transactions/:id/match-batch": _covered([f"POST {_V}/transactions/:id/match-batch", "gnubok_match_batch_allocate"]),
  "POST /api/transactions/:id/match-invoice": _covered([f"POST {_V}/transactions/:id/match-invoice", "gnubok_match_transaction_to_invoice"]),
  "POST /api/transactions/:id/match-supplier-invoice": _covered([f"POST {_V}/transactions/:id/match-supplier-invoice"]),
  "POST /api/transactions/:id/match-expense-payout": _covered([f"POST {_V}/transactions/:id/match-expense-payout", "gnubok_match_expense_payout"]),
  "POST /api/transactions/:id/match-rot-rut-payout": _covered(["gnubok_settle_rot_rut_payout"]),
  "POST /api/transactions/:id/refresh-exchange-rate": _covered([f"POST {_V}/transactions/:id/refresh-exchange-rate"]),
  "POST /api/transactions/bulk-book": _covered([f"POST {_V}/transactions/bulk-book", "gnubok_bulk_book_transactions"]),
  "POST /api/transactions/previous-system": _covered(
    ["gnubok_bulk_ignore_transactions"],
    "the tool ignores the unbooked rows of one cash account before a date the agent names; the dashboard takes the date from the SIE import (crm#1954)",
  ),
  "POST /api/transactions/suggest-categories": _covered(["gnubok_suggest_categories"]),
  # Cash accounts
  "POST /api/cash-accounts": _covered([f"POST {_V}/cash-accounts", "gnubok_create_cash_account"]),
  "PATCH /api/cash-accounts/:id": _covered([f"PATCH {_V}/cash-accounts/:id", "gnubok_update_cash_account"], "the ledger account is not editable on any door"),
  "DELETE /api/cash-accounts/:id": _gap(
    "P3",
    "removing a wrongly synced, unbooked bank account (#3130) deletes bank rows; whether an API key or agent may do that is a product call, so it ships dashboard-only",
  ),
  "POST /api/cash-accounts/:id/archive": _gap(
    "P3",
    "archiving a mistakenly connected bank account (PH 222) hides its open rows; like removal it ships dashboard-only until it is decided whether an API key or agent may do that",
  ),
  "POST /api/cash-accounts/:id/primary": _covered([f"POST {_V}/cash-accounts/:id/set-primary", "gnubok_set_primary_cash_account"]),
  "PUT /api/cash-accounts/payee-defaults": _covered([f"PUT {_V}/cash-accounts/payee-defaults", "gnubok_set_invoice_payee_default"]),
  # Reconciliation
  "POST /api/reconciliation/bank/run": _covered([f"POST {_V}/reconciliation/bank/run"]),
  "POST /api/reconciliation/bank/link": _covered(
    [
      f"POST {_V}/transactions/:id/link-journal-entry",
      f"POST {_V}/reconciliation/accounts/:accountKey/links",
      "gnubok_link_transaction_to_journal_entry",
      "gnubok_reconcile_match",
    ]
  ),
  "POST /api/reconciliation/bank/confirm-suggestions": _covered(
    [f"POST {_V}/reconciliation/accounts/:accountKey/links", "gnubok_reconcile_match"], "use_proposals; bulk reject has no API"
  ),
  "POST /api/reconciliation/bank/mark-opening-balance": _gap("P3", "re-tag a voucher as opening balance"),
  "POST /api/reconciliation/accounts/:accountKey/links": _covered([f"POST {_V}/reconciliation/accounts/:accountKey/links", "gnubok_reconcile_match"]),
  "DELETE /api/reconciliation/accounts/:accountKey/links/:linkId": _covered(
    [f"DELETE {_V}/reconciliation/accounts/:accountKey/links/:linkId", "gnubok_reconcile_unmatch"]
  ),
  "POST /api/reconciliation/accounts/:accountKey/items/:itemId/ignore": _covered([f"POST {_V}/reconciliation/accounts/:accountKey/items/:itemId/ignore"]),
  "POST /api/reconciliation/accounts/:accountKey/residual": _covered([f"POST {_V}/reconciliation/accounts/:accountKey/residual", "gnubok_reconcile_residual"]),
  "POST /api/reconciliation/accounts/:accountKey/signoff": _covered([f"POST {_V}/reconciliation/accounts/:accountKey/signoff", "gnubok_reconcile_signoff"]),
  "POST /api/reconciliation/accounts/:accountKey/signoff/:signoffId/reopen": _covered(
    [f"POST {_V}/reconciliation/accounts/:accountKey/signoff/:signoffId/reopen"]
  ),
  "POST /api/reconciliation/accounts/:accountKey/attachments": _gap("P3", "balansdag underlag for an account"),
  "DELETE /api/reconciliation/accounts/:accountKey/attachments/:attachmentId": _gap("P3"),
  # Documents and archive
  "POST /api/documents": _covered([f"POST {_V}/documents", "gnubok_upload_document"]),
  "POST /api/documents/uploads": _covered(
    [f"POST {_V}/documents", "gnubok_create_document_upload"], "v1 uploads in one multipart call, without the reserved URL"
  ),
  "DELETE /api/documents/:id": _covered([f"DELETE {_V}/documents/:id", "gnubok_delete_document"]),
  "POST /api/documents/:id/link": _covered([f"POST {_V}/documents/:id/link", "gnubok_link_document_to_voucher"]),
  "POST /api/documents/:id/detach": _gap("P3", "detach a duplicate underlag from a posted verifikat"),
  "POST /api/documents/:id/versions": _gap("P3", "new version of a document"),
  "POST /api/documents/:id/admission": _gap("P3", "admit or discard a held document"),
  "POST /api/documents/:id/classification": _covered([f"PUT {_V}/documents/:id/type", "gnubok_set_document_type"]),
  "POST /api/documents/:id/extraction/fields": _gap("P3", "settle extracted fields on an archive document"),
  "POST /api/arkiv/facts/:id/revert": _gap("P3", "revert a company fact (gnubok_propose_fact stages new ones)"),
  "POST /api/arkiv/findings/:id": _gap("P3", "close an Arkiv finding"),
  # Imports
  "POST /api/import/sie/parse": _covered(["gnubok_sie_preflight"]),
  # The append preview (issue #108): the MCP preflight and staging carry the
  # same plan; v1 refuses at submit with the same verdicts.
  "POST /api/import/sie/append-plan": _covered(["gnubok_sie_preflight", "gnubok_import_sie", f"POST {_V}/imports/sie"]),
  "POST /api/import/sie/upload": _covered([f"POST {_V}/imports/sie/upload", "gnubok_create_sie_upload"]),
  "POST /api/import/sie/execute": _covered([f"POST {_V}/imports/sie", "gnubok_import_sie"]),
  "POST /api/import/sie/create-accounts": _covered(["gnubok_import_sie"], "the API import creates missing accounts itself"),
  "POST /api/import/sie/:id/action": _covered([f"POST {_V}/imports/sie/:id/undo", f"POST {_V}/imports/sie/:id/resume"]),
  "POST /api/import/sie/:id/replace": _covered([f"POST {_V}/imports/sie/:id/undo"], "compat route: queues the same batch storno"),
  "DELETE /api/import/sie/:id": _gap("P3", "delete a failed/pending SIE import record"),
  "DELETE /api/import/sie/:id/undo": _covered([f"POST {_V}/imports/sie/:id/undo", "gnubok_undo_sie_import"]),
  "POST /api/import/bank-file/parse": _ui_only(_PREVIEW),
  "POST /api/import/bank-file/check-duplicates": _ui_only(_PREVIEW),
  "POST /api/import/bank-file/execute": _covered([f"POST {_V}/imports/bank"]),
  "POST /api/import/bank-file/deposit-specification": _covered(
    [f"POST {_V}/imports/deposit-specification"], "v1 takes the whole file; no MCP tool (would stage file bytes)"
  ),
  "DELETE /api/import/bank-file/:id/undo": _covered([f"POST {_V}/imports/bank/:id/undo", "gnubok_undo_bank_import"]),
  "POST /api/import/skattekonto-file/parse": _ui_only(_PREVIEW),
  "POST /api/import/skattekonto-file/execute": _covered(
    [f"POST {_V}/imports/skattekonto-file"], "v1 takes the whole file; no MCP tool (would stage file bytes)"
  ),
  "POST /api/import/customers/parse": _ui_only(_PREVIEW),
  "POST /api/import/customers/execute": _covered([f"POST {_V}/customers/bulk-create", "gnubok_create_customer"], "the tool takes one customer per call"),
  "POST /api/import/suppliers/parse": _ui_only(_PREVIEW),
  "POST /api/import/suppliers/execute": _covered([f"POST {_V}/suppliers/bulk-create", "gnubok_create_supplier"], "the tool takes one supplier per call"),
  "POST /api/import/articles/parse": _ui_only(_PREVIEW),
  "POST /api/import/articles/match": _ui_only(_PREVIEW),
  "POST /api/import/articles/execute": _covered(["gnubok_create_article"], "one article per call, no bulk"),
  "DELETE /api/import/registers/:id/undo": _gap("P3", "undo a dashboard customer/supplier/article import; v1 bulk-create records no run to undo"),
  "POST /api/import/documents/preview": _ui_only(_PREVIEW),
  "POST /api/import/documents/attach": _covered(
    [f"POST {_V}/documents", f"POST {_V}/documents/:id/link", "gnubok_upload_document", "gnubok_link_documents_to_vouchers"]
  ),
  "POST /api/import/opening-balance/parse": _ui_only(_PREVIEW),
  "POST /api/import/opening-balance/execute": _covered(
    [f"POST {_V}/fiscal-periods/:id/opening-balances/manual", "gnubok_set_opening_balances_manual"], "the spreadsheet parse stays UI-only; the API takes lines"
  ),
  "POST /api/import/opening-balance/correct": _covered([f"POST {_V}/fiscal-periods/:id/opening-balances/correct", "gnubok_correct_opening_balances"]),
  "POST /api/import/opening-balance/correct-inline": _covered(
    [f"POST {_V}/journal-entries/:id/strike-lines", "gnubok_correct_entry_lines"], "no cascade to later years"
  ),
  "POST /api/import/opening-balance/split-per-project": _covered(
    [f"POST {_V}/fiscal-periods/:id/opening-balances/split-per-project", "gnubok_split_opening_balances_per_project"]
  ),
  # Customers, articles, sales
  "POST /api/customers": _covered([f"POST {_V}/customers", "gnubok_create_customer"]),
  "PATCH /api/customers/:id": _covered([f"PATCH {_V}/customers/:id", "gnubok_update_customer"]),
  "POST /api/customers/merge": _covered([f"POST {_V}/customers/merge", "gnubok_merge_customers"]),
  "POST /api/customers/merge/undo": _covered([f"POST {_V}/customers/merges/:mergeId/undo"]),
  "DELETE /api/customers/:id": _covered([f"DELETE {_V}/customers/:id"]),
  "PATCH /api/customers/:id/collections-exclusion": _gap(
    "P3",
    "\"Skicka aldrig till inkasso\" on a customer; served only while collections is offered, joins PATCH /api/v1/customers/:id when collections leaves the dark launch",
  ),
  "PATCH /api/customers/:id/reminders-exclusion": _gap(
    "P3",
    "\"Skicka aldrig påminnelser\" on a customer; joins PATCH /api/v1/customers/:id when reminders leave the dark launch (accounted#104)",
  ),
  "POST /api/articles": _covered(["gnubok_create_article"]),
  "PATCH /api/articles/:id": _covered(["gnubok_update_article"]),
  "DELETE /api/articles/:id": _gap("P3"),
  "POST /api/sales-orders": _covered(["gnubok_create_sales_order"]),
  "PATCH /api/sales-orders/:id": _gap("P3", "edit a draft kundorder"),
  "DELETE /api/sales-orders/:id": _gap("P3"),
  "POST /api/sales-orders/:id/transition": _covered(["gnubok_transition_sales_order"]),
  "POST /api/sales-orders/:id/deliver": _covered(["gnubok_register_sales_order_delivery"]),
  "POST /api/sales-orders/:id/create-invoice": _covered(["gnubok_create_invoice_from_sales_order"]),
  # Customer invoices
  "POST /api/invoices": _covered([f"POST {_V}/invoices", "gnubok_create_invoice"]),
  "PATCH /api/invoices/:id": _covered([f"PATCH {_V}/invoices/:id", "gnubok_update_invoice"]),
  "DELETE /api/invoices/:id": _covered([f"DELETE {_V}/invoices/:id", "gnubok_delete_draft_invoice"]),
  "POST /api/invoices/:id/finalize": _gap(
    "P3", "number a draft without sending it; over v1 and MCP the number is allocated when the invoice is sent or marked sent"
  ),
  "POST /api/invoices/:id/book": _covered([f"POST {_V}/invoices/:id/book", "gnubok_book_invoice"]),
  "POST /api/invoices/bulk-book": _covered([f"POST {_V}/invoices/bulk-book", "gnubok_bulk_book_invoices"]),
  "POST /api/invoices/:id/send": _covered([f"POST {_V}/invoices/:id/send", "gnubok_send_invoice"]),
  "POST /api/invoices/:id/attachments": _covered(
    [f"POST {_V}/invoices/:id/send", "gnubok_send_invoice"],
    "attachment_document_ids attaches at send time",
  ),
  "DELETE /api/invoices/:id/attachments/:documentId": _gap("P3", "take a file off a draft before it is sent"),
  "POST /api/invoices/:id/underlag": _covered([f"POST {_V}/invoices/:id/underlag", "gnubok_attach_invoice_underlag"]),
  "DELETE /api/invoices/:id/underlag/:documentId": _covered(
    [
      f"DELETE {_V}/invoices/:id/underlag/:documentId",
      "gnubok_detach_invoice_underlag",
    ]
  ),
  "POST /api/invoices/:id/mark-sent": _covered([f"POST {_V}/invoices/:id/mark-sent", "gnubok_mark_invoice_as_sent"]),
  "POST /api/invoices/:id/mark-paid": _covered([f"POST {_V}/invoices/:id/mark-paid", "gnubok_mark_invoice_as_paid"]),
  "POST /api/invoices/:id/link-to-voucher": _covered(["gnubok_link_invoice_to_voucher"]),
  "POST /api/invoices/:id/quote-status": _covered([f"POST {_V}/invoices/:id/quote-status", "gnubok_set_quote_status"]),
  "POST /api/invoices/:id/cancel": _covered([f"POST {_V}/invoices/:id/cancel", "gnubok_cancel_quote_or_proforma"]),
  "POST /api/invoices/:id/convert": _covered(["gnubok_convert_invoice"]),
  "POST /api/invoices/:id/convert-to-order": _covered(["gnubok_convert_invoice"], "target order"),
  "POST /api/invoices/:id/peppol": _covered(
    [f"POST {_V}/invoices/:id/send-peppol", "gnubok_send_invoice_peppol"], "staging alone has no door; send stages first"
  ),
  "POST /api/invoices/:id/peppol/send": _covered([f"POST {_V}/invoices/:id/send-peppol", "gnubok_send_invoice_peppol"]),
  "POST /api/invoices/:id/customer-loss": _covered(
    ["gnubok_record_customer_loss"],
    "served while CUSTOMER_LOSS_ENABLED is set",
  ),
  "POST /api/invoices/:id/digital-mailbox/send": _covered(["gnubok_send_invoice"], "channel kivra or billo; no v1 route"),
  # Digital mailboxes (Kivra, Billo): connecting the company's own mailbox
  # and the company as a sender. Billo's mailbox needs the admin's BankID
  # personnummer, read from their login, which an API key has no login for.
  "POST /api/digital-mailboxes/:provider/receive": _gap("P3", "connect a Kivra or Billo mailbox to the Inkorg"),
  "DELETE /api/digital-mailboxes/:provider/receive": _gap("P3", "disconnect a Kivra or Billo mailbox"),
  "POST /api/digital-mailboxes/:provider/send": _gap("P3", "activate sending through Kivra or Billo"),
  "DELETE /api/digital-mailboxes/:provider/send": _gap("P3", "stop sending through Kivra or Billo"),
  "POST /api/digital-mailboxes/:provider/sync": _gap("P3", "read a connected mailbox now; the cron reads it every 10 minutes"),
  "POST /api/parties/:id/setoffs": _covered(
    [f"POST {_V}/setoffs", "gnubok_book_counterparty_setoff"],
    "served while COUNTERPARTY_SETOFF_ENABLED is set",
  ),
  "POST /api/invoices/:id/collection": _covered(
    ["POST /api/v1/companies/:companyId/invoices/:id/collection", "gnubok_send_invoice_to_collection"],
    "served while collections is switched on; attestations (no delivery record, an import, a customer answer, an unsynced bank) are a person's in the browser, and only a person approves the staged handover (REST: stage=true only, STAGE_REQUIRED otherwise)",
  ),
  "POST /api/invoices/:id/collection/actions": _covered(
    ["POST /api/v1/companies/:companyId/invoices/:id/collection/actions", "gnubok_collection_case_action"],
    "served while collections is switched on; escalations are approved by a person in the browser (REST: stage=true only for them, STAGE_REQUIRED otherwise)",
  ),
  "POST /api/invoices/:id/collection/forwards": _gap(
    "P3",
    "retry a payment report the collections provider did not take, or mark a partly ignored one as handled",
  ),
  "POST /api/collections/settlements/:id/book": _covered(
    ["POST /api/v1/companies/:companyId/collections/settlements/:settlementId/book", "gnubok_book_collection_settlement"],
    "served while collections is switched on; the staged booking pins the payout's lines and amount, and a possible duplicate stays a person's answer",
  ),
  "POST /api/collections/settlements/:id/duplicate": _gap(
    "P2",
    "answer a payout held as a possible duplicate: book it, or mark it handled elsewhere with a reason",
  ),
  "POST /api/collections/payments/:id/book": _covered(
    ["POST /api/v1/companies/:companyId/collections/payments/:paymentId/book", "gnubok_book_collected_payment"],
    "served while collections is switched on",
  ),
  "POST /api/collections/payments/:id/rebook": _gap(
    "P2",
    "storno and book again a payment the debtor made to the collections provider (the sanctioned correction)",
  ),
  "POST /api/invoices/:id/collection/possible-payments": _gap(
    "P3",
    "say that a bank row the collections sweep found pays something else (booking the row answers it too)",
  ),
  "POST /api/invoices/:id/refresh-exchange-rate": _gap("P3"),
  "POST /api/invoices/:id/send-payment-confirmation": _gap("P3", "email a betalningsbekräftelse"),
  "POST /api/invoices/:id/resend": _gap("P3", "email an already emailed invoice again as a copy (crm#1339)"),
  "POST /api/invoices/:id/uncredit": _gap(
    "P2",
    "undo the credit of an invoice whose credit note never reached the customer (Ångra kreditering); dashboard first, the supplier side has v1 supplier-invoices/:id/uncredit and gnubok_uncredit_supplier_invoice",
  ),
  "POST /api/invoices/self-billed": _covered(
    [f"POST {_V}/invoices"], "is_self_billed: true runs the same service (createSelfBilledSaleInvoice); gnubok_create_invoice has no such argument"
  ),
  "POST /api/invoices/late-payment-interest/invoices": _gap(
    "P2",
    "create räntefakturor that mark the invoices they charge; POST /invoices makes the same draft (lines on 8313, vat_treatment outside_scope) but leaves the interest chargeable on the report",
  ),
  "POST /api/invoices/preview-pdf": _ui_only(_PREVIEW),
  "POST /api/invoices/preview-email": _ui_only(_PREVIEW),
  "POST /api/invoices/recurring": _covered(["gnubok_create_recurring_schedule"]),
  "PATCH /api/invoices/recurring/:id": _covered(["gnubok_update_recurring_schedule"]),
  "DELETE /api/invoices/recurring/:id": _gap("P3", "delete a schedule (pause is covered by gnubok_update_recurring_schedule)"),
  "POST /api/invoices/recurring/:id/run": _gap("P3", "run a schedule now"),
  # Autogiro v1 (pilot, AUTOGIRO_COMPANY_IDS): the dashboard first; the
  # operations for v1 and MCP follow once a real debit has run.
  "PUT /api/invoices/autogiro/settings": _gap("P2", "Autogiro agreement (Bankgirot Kundnummer and bankgiro)"),
  "POST /api/invoices/autogiro/mandates": _gap("P2", "register an existing Autogiro mandate on a customer"),
  "PATCH /api/invoices/autogiro/mandates/:id": _gap("P2", "link an Autogiro payer number to a customer"),
  "POST /api/invoices/autogiro/mandates/:id/cancel": _gap("P2", "cancel an Autogiro mandate (file for the bank)"),
  "POST /api/invoices/autogiro/debit-files": _gap("P2", "write the Autogiro payment file for due invoices"),
  "POST /api/invoices/autogiro/debit-files/:id/withdraw": _gap("P2", "withdraw an Autogiro payment file not yet reported"),
  "POST /api/invoices/autogiro/reports": _gap("P2", "read a Bankgirot Autogiro report (payments, mandates)"),
  "POST /api/invoices/autogiro/settle": _gap("P2", "settle Autogiro debits from the bank deposit without a report"),
  "POST /api/invoices/reminders/action": _machine("machine endpoint: public token link for the invoice recipient"),
  "POST /api/reminders/automatic": _ui_only(
    "a person lets the daily reminder batch send itself after three clean batches; no machine door changes who approves reminders (accounted#104)",
  ),
  "POST /api/reminders/send": _ui_only(
    "a person picks which customers get a reminder email now, with the bank check shown; no machine door sends reminders (accounted#104)",
  ),
  # Suppliers and supplier invoices
  "POST /api/suppliers": _covered([f"POST {_V}/suppliers", "gnubok_create_supplier"]),
  "PUT /api/suppliers/:id": _covered([f"PATCH {_V}/suppliers/:id", "gnubok_update_supplier"]),
  "DELETE /api/suppliers/:id": _covered([f"DELETE {_V}/suppliers/:id", "gnubok_archive_supplier"]),
  "POST /api/supplier-invoices": _covered([f"POST {_V}/supplier-invoices", "gnubok_create_supplier_invoice_from_inbox"]),
  "PUT /api/supplier-invoices/:id": _covered([f"PATCH {_V}/supplier-invoices/:id", "gnubok_update_supplier_invoice"]),
  "DELETE /api/supplier-invoices/:id": _covered([f"DELETE {_V}/supplier-invoices/:id", "gnubok_delete_supplier_invoice"]),
  "POST /api/supplier-invoices/:id/approve": _covered([f"POST {_V}/supplier-invoices/:id/approve", "gnubok_approve_supplier_invoice"]),
  "POST /api/supplier-invoices/:id/reject": _covered([f"POST {_V}/supplier-invoices/:id/reject"]),
  "PUT /api/supplier-invoices/attest-policy": _covered(
    [f"PUT {_V}/supplier-invoices/attest-policy"], "owners and admins; no MCP tool: who controls payments is a person's decision"
  ),
  "PUT /api/supplier-invoices/attest-policy/mail": _ui_only(_PREFS),
  "POST /api/supplier-invoices/attest-policy/substitutes": _covered(
    [f"POST {_V}/supplier-invoices/attest-substitutes"], "no MCP tool: who may release a payment is a person's decision"
  ),
  "DELETE /api/supplier-invoices/attest-policy/substitutes/:id": _covered(
    [f"DELETE {_V}/supplier-invoices/attest-substitutes/:id"], "no MCP tool: who may release a payment is a person's decision"
  ),
  "POST /api/attest/:token/decision": _ui_only(_ATTEST_LINK),
  "POST /api/attest/lista/:token/decisions": _ui_only(_ATTEST_LIST_LINK),
  "POST /api/supplier-invoices/:id/book": _covered([f"POST {_V}/supplier-invoices/:id/book", "gnubok_book_supplier_invoice"]),
  "POST /api/supplier-invoices/:id/mark-paid": _covered([f"POST {_V}/supplier-invoices/:id/mark-paid"]),
  "POST /api/supplier-invoices/:id/credit": _covered([f"POST {_V}/supplier-invoices/:id/credit", "gnubok_credit_supplier_invoice"]),
  "POST /api/supplier-invoices/:id/uncredit": _covered([f"POST {_V}/supplier-invoices/:id/uncredit", "gnubok_uncredit_supplier_invoice"]),
  "POST /api/supplier-invoices/:id/link-to-voucher": _covered(["gnubok_link_supplier_invoice_to_voucher"]),
  "POST /api/supplier-invoices/:id/unlink-voucher": _gap(
    "P2",
    "the undo of a voucher link is dashboard-only so far: no v1 route and no MCP tool; the rules sit in unlink_supplier_invoice_from_voucher, so a door only has to call unlinkSupplierInvoiceFromVoucher",
  ),
  "POST /api/supplier-invoices/:id/bank-entered": _covered([f"POST {_V}/supplier-invoices/:id/bank-entered"]),
  "POST /api/supplier-invoices/:id/payee": _covered(
    ["gnubok_confirm_supplier_payee"],
    "an agent stages the approval of new bank details, a person approves it in the web UI; rejecting is the person's own act there, and neither has a v1 door (a person vouches for the account)",
  ),
  "PATCH /api/supplier-invoices/:id/items/:itemId": _covered(
    [f"PATCH {_V}/supplier-invoices/:id/items/:itemId", "gnubok_update_supplier_invoice_item_account"]
  ),
  "POST /api/supplier-invoices/payment-batches": _covered([f"POST {_V}/supplier-payment-batches", "gnubok_create_supplier_payment_batch"]),
  "POST /api/supplier-invoices/payment-batches/:id/cancel": _covered(
    [f"POST {_V}/supplier-payment-batches/:id/cancel", "gnubok_cancel_supplier_payment_batch"]
  ),
  "POST /api/supplier-invoices/payment-batches/preview": _covered([f"POST {_V}/supplier-payment-batches/preview", "gnubok_preview_supplier_payment_batch"]),
  # Bank payments (payment initiation, lib/payments/orders)
  "POST /api/payments/orders": _covered([f"POST {_V}/payment-orders", "gnubok_prepare_payments"], "an agent prepares drafts; a person approves and signs"),
  "POST /api/payments/orders/approve": _covered(
    [f"POST {_V}/payment-orders/approve"], "attestation is a person's act: v1 only (an API key is a person's tool), no MCP tool"
  ),
  "POST /api/payments/orders/unapprove": _covered([f"POST {_V}/payment-orders/unapprove"]),
  "POST /api/payments/orders/:id/cancel": _covered([f"POST {_V}/payment-orders/:id/cancel", "gnubok_cancel_payment_order"]),
  "POST /api/payments/orders/skattekonto": _covered(
    [f"POST {_V}/payment-orders", "gnubok_prepare_payments"],
    "payment-orders.prepare with skattekonto: the same service (prepare-skattekonto.ts); approving and signing are the supplier payments' doors",
  ),
  "POST /api/payments/orders/:id/resolve": _ui_only(
    "a person attests what the bank cannot tell (a payment that never reached the bank, or one paid): never an agent"
  ),
  "POST /api/payments/signing": _ui_only(_PAYMENT_SIGNING),
  "POST /api/payments/signing/:id/poll": _ui_only(_PAYMENT_SIGNING),
  "POST /api/payments/signing/:id/restart": _ui_only(_PAYMENT_SIGNING),
  "POST /api/payments/signing/:id/second-signature": _ui_only(_PAYMENT_SIGNING),
  "POST /api/payments/allowance-requests": _ui_only(
    "asking the operators for more included bank payments a month: a support request from a person, answered by hand"
  ),
  "POST /api/payments/verification": _covered(
    [f"POST {_V}/payment-orders/verification/start"], "answers the provider's know-your-customer form link, which a signatory fills in and signs"
  ),
  "POST /api/payments/signing-links": _covered(
    [f"POST {_V}/payments/signing-links", "gnubok_request_payment_signature"],
    "agents and API clients request the link; the firmatecknare still signs in person with BankID",
  ),
  "DELETE /api/payments/signing-links/:id": _gap("P3", "cancel an open payment signing link (Avbryt länken on Betalningar)"),
  # The payment signing link (lib/payments/orders/signing-links): token routes a firmatecknare reaches without a login
  "POST /api/betala/:token/signing": _ui_only(_PAYMENT_SIGNING_LINK),
  "POST /api/betala/:token/signing/:id/poll": _ui_only(_PAYMENT_SIGNING_LINK),
  "POST /api/betala/:token/signing/:id/restart": _ui_only(_PAYMENT_SIGNING_LINK),
  # BankID document signing (lib/signing): agents and API clients request,
  # chase and cancel; each signer still signs in person with BankID.
  # Commitments and holdings (Bolaget): the same services as lib/operations/commitments.ts.
  "POST /api/commitments/agreements": _covered([f"POST {_V}/agreements", "gnubok_create_agreement"]),
  "PATCH /api/commitments/agreements/:id": _covered([f"PATCH {_V}/agreements/:id", "gnubok_update_agreement"]),
  "POST /api/commitments/agreements/:id/end": _covered([f"POST {_V}/agreements/:id/end", "gnubok_end_agreement"]),
  "POST /api/commitments/securities": _covered([f"POST {_V}/securities", "gnubok_create_security"]),
  "PATCH /api/commitments/securities/:id": _covered([f"PATCH {_V}/securities/:id", "gnubok_update_security"]),
  "POST /api/commitments/group-links": _covered([f"POST {_V}/group-links", "gnubok_create_group_link"]),
  "PATCH /api/commitments/group-links/:id": _covered([f"PATCH {_V}/group-links/:id", "gnubok_update_group_link"]),
  "POST /api/signing-requests": _covered([f"POST {_V}/signing-requests", "gnubok_request_signature"]),
  "POST /api/signing-requests/:id/cancel": _covered([f"POST {_V}/signing-requests/:id/cancel"]),
  "POST /api/signing-requests/:id/signers/:signerId/remind": _covered([f"POST {_V}/signing-requests/:id/signers/:signerId/remind", "gnubok_remind_signer"]),
  "POST /api/signera/:token/start": _ui_only(_SIGNING_CEREMONY),
  "POST /api/signera/:token/poll": _ui_only(_SIGNING_CEREMONY),
  "POST /api/signera/:token/cancel": _ui_only(_SIGNING_CEREMONY),
  "POST /api/signera/:token/decline": _ui_only(_SIGNING_CEREMONY),
  "POST /api/signing/me/:signerId/start": _ui_only(_SIGNING_CEREMONY),
  "POST /api/signing/me/:signerId/poll": _ui_only(_SIGNING_CEREMONY),
  "POST /api/signing/me/:signerId/cancel": _ui_only(_SIGNING_CEREMONY),
  "POST /api/signing/me/:signerId/decline": _ui_only(_SIGNING_CEREMONY),
  # The public check of a signed file (/verifiera): a read by hash for anyone holding the file, nothing it changes.
  "POST /api/verifiera": _ui_only(
    "public check of a signed file by its SHA-256 (/verifiera): it reads what the copy itself prints and changes nothing, so no machine door needs it"
  ),
  # Bank connections through Open Payments (lib/bank-feed)
  "POST /api/bank/open-payments/connections": _ui_only(_BANK_CONSENT),
  "POST /api/bank/open-payments/connections/:id/poll": _ui_only(_BANK_CONSENT),
  "POST /api/bank/open-payments/connections/:id/restart": _ui_only(_BANK_CONSENT),
  "POST /api/bank/open-payments/connections/:id/select": _gap(
    "P3",
    "choose which accounts sync after the consent and start the first import, as for Enable Banking; their ledger accounts have a door (POST /cash-accounts/change-ledgers, gnubok_change_bank_ledgers). Svea: also signs the second consent, which stays a person's act",
  ),
  "POST /api/bank/open-payments/connections/:id/sync": _covered(
    [f"POST {_V}/bank-connections/:connectionId/sync", "gnubok_sync_bank"], "both doors fall through to the Open Payments runner for its connections"
  ),
  "DELETE /api/bank/open-payments/connections/:id": _gap("P3", "remove a bank connection, as for Enable Banking"),
  "PATCH /api/bank/connections/:id/ledgers": _covered(
    [f"POST {_V}/cash-accounts/change-ledgers", "gnubok_change_bank_ledgers"], "named by cash_account_id instead of the connection account uid (crm#1663)"
  ),
  "POST /api/clients/bank-switch/remind": _ui_only(
    "a byrå mails its own clients about the one-off Enable Banking to Open Payments switch; the campaign ends with the deadline"
  ),
  "POST /api/bank/open-payments/invites": _covered(
    [f"POST {_V}/bank-feed/invites", "gnubok_bank_feed_connect_link"],
    "the signatory link (operation bank-feed.invite): the firmatecknare still signs the consent in person",
  ),
  # The signatory link (lib/bank-feed/invites): token routes a firmatecknare reaches without a login
  "POST /api/koppla/:token/connections": _ui_only(_SIGNATORY_LINK),
  "POST /api/koppla/:token/connections/:id/poll": _ui_only(_SIGNATORY_LINK),
  "POST /api/koppla/:token/connections/:id/restart": _ui_only(_SIGNATORY_LINK),
  "POST /api/koppla/:token/connections/:id/select": _ui_only(_SIGNATORY_LINK),
  "POST /api/koppla/:token/connections/:id/sync": _ui_only(_SIGNATORY_LINK),
  "DELETE /api/koppla/:token/connections/:id": _ui_only(_SIGNATORY_LINK),
  "POST /api/koppla/:token/verification/start": _ui_only(_SIGNATORY_LINK),
  # Expenses, mileage, webshop
  "POST /api/expense-claims": _covered([f"POST {_V}/expense-claims", "gnubok_create_expense_claim"]),
  "DELETE /api/expense-claims/:id": _covered([f"DELETE {_V}/expense-claims/:id", "gnubok_delete_expense_claim"]),
  "POST /api/expense-claims/payouts": _covered([f"POST {_V}/expense-claims/payouts", "gnubok_record_expense_payout"]),
  "POST /api/expense-claims/suggest-template": _ui_only(_PREVIEW),
  "POST /api/mileage/trips": _covered(["gnubok_log_mileage_trip"]),
  "PATCH /api/mileage/trips/:id": _gap("P3"),
  "DELETE /api/mileage/trips/:id": _gap("P3"),
  "POST /api/mileage/book": _covered(["gnubok_book_mileage_period"]),
  "POST /api/mileage/salary-push": _gap(
    "P2",
    "push milersättning to a salary run and claim the trips (monthly payroll). An agent can only type the amount as a payslip line (gnubok_add_payslip_line), which leaves the trips unclaimed, so gnubok_book_mileage_period can book them a second time",
  ),
  "POST /api/webshop-orders/:id/book": _covered([f"POST {_V}/webshop-orders/:orderId/book", "gnubok_book_webshop_order"]),
  "POST /api/webshop-orders/:id/create-invoice": _gap("P3"),
  "POST /api/webshop-orders/:id/mark-booked": _gap("P3"),
  "DELETE /api/webshop-orders/:id/mark-booked": _gap("P3"),
  "POST /api/webshop-orders/:id/underlag": _gap("P3", "retry the orderunderlag PDF on a booked order"),
  "POST /api/webshop-orders/bulk-book": _gap("P3"),
  "POST /api/webshop-orders/kustom-settlement": _gap("P3", "read a Kustom settlement report (CSV) onto the Orders page"),
  "PUT /api/webshop-orders/settings": _gap("P3", "payment-method mapping and accounts per country"),
  # POS sales (kassasystem via Fortknox Connect): lib/operations/pos-sales.ts
  "POST /api/pos-sales/connections": _covered([f"POST {_V}/pos-sales/connections", "gnubok_connect_pos_venue"]),
  "POST /api/pos-sales/connections/:id/disconnect": _covered(
    [
      f"POST {_V}/pos-sales/connections/:connectionId/disconnect",
      "gnubok_disconnect_pos_connection",
    ]
  ),
  "PATCH /api/pos-sales/connections/:id/settings": _covered(
    [
      f"PATCH {_V}/pos-sales/connections/:connectionId/settings",
      "gnubok_update_pos_settings",
    ]
  ),
  "POST /api/pos-sales/days/:id/book": _covered([f"POST {_V}/pos-sales/days/:dayId/book", "gnubok_book_pos_sales_day"]),
  "POST /api/pos-sales/fetch": _covered([f"POST {_V}/pos-sales/fetch"]),
  # Liquidity forecast rows (lib/forecast/rows.ts): written directly, not bookkeeping
  "POST /api/reports/cash-forecast/rows": _covered(
    [f"POST {_V}/cash-forecast-rows", "gnubok_upsert_cash_forecast_rows"],
    "the API names each row by external_source + external_id; a row a person types in has no outside key",
  ),
  "POST /api/reports/cash-forecast/rows/:id/cancel": _covered([f"POST {_V}/cash-forecast-rows/cancel", "gnubok_cancel_cash_forecast_row"]),
  # VAT, tax, ROT/RUT
  "POST /api/reports/vat-declaration/filings": _covered([f"POST {_V}/reports/vat-declaration/filings", "gnubok_mark_vat_period_filed"]),
  "DELETE /api/reports/vat-declaration/filings": _covered([f"DELETE {_V}/reports/vat-declaration/filings", "gnubok_unmark_vat_period_filed"]),
  "POST /api/reports/vat-declaration/rc-basis-gaps/fix": _gap("P3", "add the missing reverse-charge basbelopp pair"),
  "POST /api/reports/vat-declaration/check-reviews": _covered(["gnubok_mark_vat_check_reviewed"], "staged; a person approves the agent's review"),
  "DELETE /api/reports/vat-declaration/check-reviews": _ui_only("taking back a VAT warning review is the reviewer's own act in the momsdeklaration view"),
  "POST /api/reports/vat-declaration/not-momsredovisning": _covered(["gnubok_mark_not_momsredovisning"], "staged; a person approves the agent's mark"),
  "DELETE /api/reports/vat-declaration/not-momsredovisning": _covered(
    ["gnubok_withdraw_not_momsredovisning"], "staged; a person approves the agent's withdrawal"
  ),
  "PUT /api/reports/ink3/inputs": _gap(
    "P2",
    "INK3 account treatments, the allmännyttig statement and ruta overrides; v1 and MCP read the underlag only in this step (product decision on #47)",
  ),
  "PUT /api/bookkeeping/fiscal-periods/:id/ef-declaration/inputs": _gap(
    "P2",
    "the enskild firma's NE-bilaga sida 2 inputs; MCP gnubok_preview_ef_declaration takes them per call in this step",
  ),
  "POST /api/vat/validate": _ui_only("read-only VIES VAT-number check for a form, exposed as POST"),
  "POST /api/tax-assessment-notices": _gap("P3", "register a slutskattebesked"),
  "PATCH /api/tax-assessment-notices/:id": _gap("P3"),
  "POST /api/tax-deadlines/generate": _gap("P3", "regenerate tax deadlines"),
  "POST /api/skatteverket/tax-payments/:period/mark-paid": _gap("P3", "mark AGI period tax paid"),
  "POST /api/deadlines": _gap("P3", "custom deadline"),
  "PUT /api/deadlines/:id": _gap("P3"),
  "DELETE /api/deadlines/:id": _covered(
    ["gnubok_delete_deadline"], "one added by hand is deleted, a generated one dismissed, through the same service (lib/deadlines/removal.ts); no v1 route yet"
  ),
  "POST /api/deadlines/:id/complete": _covered(
    [
      f"POST {_V}/deadlines/:id/complete",
      f"POST {_V}/reports/vat-declaration/filings",
      "gnubok_complete_deadline",
      "gnubok_mark_vat_period_filed",
      "gnubok_mark_agi_period_filed",
    ],
    "any deadline by its id, either way (crm#1848); the moms and AGI deadlines also by period, with the filing date",
  ),
  "POST /api/rot-rut/payout-file": _covered(["gnubok_generate_rot_rut_file"]),
  "POST /api/rot-rut/beslut/import": _covered(["gnubok_import_rot_rut_beslut"]),
  "PATCH /api/rot-rut/payout-requests/:id": _gap(
    "P3",
    "begäran lifecycle by hand: submitted, paid, partially paid (with the decided total), rejected, cancelled; only the decision file has a door (gnubok_import_rot_rut_beslut)",
  ),
  "POST /api/rot-rut/payout-requests/:id/link-voucher": _covered(["gnubok_link_rot_rut_payout_voucher"]),
  "POST /api/rot-rut/payout-requests/:id/settle": _covered(["gnubok_settle_rot_rut_payout"]),
  "POST /api/rot-rut/payout-requests/:id/reclaim": _gap("P3", "book a refused share back onto the customer"),
  # Assets
  "POST /api/assets": _covered([f"POST {_V}/assets", "gnubok_create_asset"]),
  "PATCH /api/assets/:id": _covered([f"PATCH {_V}/assets/:id", "gnubok_update_asset"]),
  "DELETE /api/assets/:id": _covered([f"DELETE {_V}/assets/:id", "gnubok_delete_asset"]),
  "POST /api/assets/:id/dispose": _covered([f"POST {_V}/assets/:id/dispose", "gnubok_dispose_asset"]),
  # The component register (K3 17.4-17.5): add, change and remove are the
  # full component list of PATCH /assets/:id (component_id names an
  # existing one).
  "POST /api/assets/:id/components": _covered([f"PATCH {_V}/assets/:id", "gnubok_update_asset"]),
  "PATCH /api/assets/:id/components/:componentId": _covered([f"PATCH {_V}/assets/:id", "gnubok_update_asset"]),
  "DELETE /api/assets/:id/components/:componentId": _covered([f"PATCH {_V}/assets/:id", "gnubok_update_asset"]),
  "POST /api/assets/:id/components/:componentId/replace": _covered([f"POST {_V}/assets/:id/components/:componentId/replace", "gnubok_replace_asset_component"]),
  "POST /api/assets/:id/value-adjustments": _covered([f"POST {_V}/assets/:id/value-adjustments", "gnubok_post_asset_value_adjustment"]),
  "PATCH /api/assets/:id/identification": _gap(
    "P3", "a building's fastighetsbeteckning and taxeringsvärde, a vehicle's registration number and bilförmån; dashboard first behind BOLAGET_COMPANY_IDS"
  ),
  # Payroll
  "POST /api/salary/employees": _covered([f"POST {_V}/employees", "gnubok_create_employee"]),
  "PATCH /api/salary/employees/:id": _covered([f"PATCH {_V}/employees/:id", "gnubok_update_employee"]),
  "DELETE /api/salary/employees/:id": _covered([f"DELETE {_V}/employees/:id", "gnubok_delete_employee"]),
  "POST /api/salary/employees/:id/absence": _covered([f"PUT {_V}/employees/:id/absence", "gnubok_register_absence"]),
  "DELETE /api/salary/employees/:id/absence": _covered([f"DELETE {_V}/employees/:id/absence", "gnubok_delete_absence"]),
  "POST /api/salary/employees/:id/benefits": _covered([f"POST {_V}/employees/:id/benefits", "gnubok_add_employee_benefit"]),
  "PATCH /api/salary/employees/:id/benefits/:benefitId": _covered([f"PATCH {_V}/employees/:id/benefits/:benefitId", "gnubok_update_employee_benefit"]),
  "DELETE /api/salary/employees/:id/benefits/:benefitId": _covered([f"DELETE {_V}/employees/:id/benefits/:benefitId", "gnubok_delete_employee_benefit"]),
  "POST /api/salary/employees/:id/recurring-lines": _covered([f"POST {_V}/employees/:id/recurring-lines", "gnubok_add_employee_recurring_line"]),
  "PATCH /api/salary/employees/:id/recurring-lines/:lineId": _covered(
    [f"PATCH {_V}/employees/:id/recurring-lines/:lineId", "gnubok_update_employee_recurring_line"]
  ),
  "DELETE /api/salary/employees/:id/recurring-lines/:lineId": _covered(
    [f"DELETE {_V}/employees/:id/recurring-lines/:lineId", "gnubok_delete_employee_recurring_line"]
  ),
  "POST /api/salary/employees/:id/worked-hours": _covered([f"PUT {_V}/employees/:id/worked-days", "gnubok_set_worked_days"]),
  "POST /api/salary/employees/:id/worked-hours/batch": _covered([f"PUT {_V}/employees/:id/worked-days", "gnubok_set_worked_days"]),
  "DELETE /api/salary/employees/:id/worked-hours": _covered([f"DELETE {_V}/employees/:id/worked-days", "gnubok_delete_worked_days"]),
  "PUT /api/salary/employees/:id/opening-balances": _covered([f"PUT {_V}/employees/:id/opening-balances", "gnubok_set_employee_opening_balances"]),
  # OB and overtime premium rules: v1 only for now; an MCP tool is a follow-up.
  "POST /api/salary/premium-rules": _covered([f"POST {_V}/salary/premium-rules"]),
  "PATCH /api/salary/premium-rules/:id": _covered([f"PATCH {_V}/salary/premium-rules/:id"]),
  "DELETE /api/salary/premium-rules/:id": _covered([f"DELETE {_V}/salary/premium-rules/:id"]),
  "POST /api/salary/runs": _covered([f"POST {_V}/salary-runs", "gnubok_create_salary_run"]),
  "PATCH /api/salary/runs/:id": _covered([f"PATCH {_V}/salary-runs/:id", "gnubok_update_salary_run"]),
  "DELETE /api/salary/runs/:id": _covered([f"DELETE {_V}/salary-runs/:id"]),
  "POST /api/salary/runs/:id/calculate": _covered([f"POST {_V}/salary-runs/:id/calculate", "gnubok_calculate_salary_run"]),
  "POST /api/salary/runs/:id/review": _covered([f"POST {_V}/salary-runs/:id/calculate"], "v1 calculate advances draft to review"),
  "POST /api/salary/runs/:id/revert": _covered([f"POST {_V}/salary-runs/:id/revert", "gnubok_revert_salary_run"]),
  "POST /api/salary/runs/:id/approve": _covered([f"POST {_V}/salary-runs/:id/approve"]),
  "POST /api/salary/runs/:id/unapprove": _covered([f"POST {_V}/salary-runs/:id/unapprove", "gnubok_unapprove_salary_run"]),
  "POST /api/salary/runs/:id/paid": _covered([f"POST {_V}/salary-runs/:id/mark-paid", "gnubok_mark_salary_run_paid"]),
  "POST /api/salary/runs/:id/book": _covered([f"POST {_V}/salary-runs/:id/book", "gnubok_book_salary_run"]),
  "POST /api/salary/runs/:id/correct": _covered([f"POST {_V}/salary-runs/:id/correct", "gnubok_correct_salary_run"]),
  "POST /api/salary/runs/:id/payment/pain001": _covered(
    [f"POST {_V}/salary-runs/:id/payment-file"],
    "new version with new_version + confirm_previous_not_approved; no MCP door builds payment files",
  ),
  "POST /api/salary/runs/:id/payment/pay-via-bank": _gap(
    "P2",
    "prepare a salary run as bank payments, one per employee (lib/salary/payment/pay-via-bank.ts): the dashboard only in v1, no v1 endpoint or MCP tool yet; approving and signing them are the supplier payments' doors",
  ),
  "POST /api/salary/runs/:id/payslips/send": _covered([f"POST {_V}/salary-runs/:id/send-payslips", "gnubok_send_payslips"]),
  "POST /api/salary/runs/:id/employees": _covered([f"POST {_V}/salary-runs/:id/employees", "gnubok_add_salary_run_employee"]),
  "PATCH /api/salary/runs/:id/employees/:employeeId": _covered([f"PATCH {_V}/salary-runs/:id/employees/:employeeId", "gnubok_set_run_salary"]),
  "DELETE /api/salary/runs/:id/employees/:employeeId": _covered([f"DELETE {_V}/salary-runs/:id/employees/:employeeId", "gnubok_remove_salary_run_employee"]),
  "POST /api/salary/runs/:id/employees/:employeeId/expense-claims": _covered(
    [f"POST {_V}/salary-runs/:id/employees/:employeeId/expense-claims", "gnubok_attach_salary_expense_claims"]
  ),
  "POST /api/salary/runs/:id/lines": _covered([f"POST {_V}/salary-runs/:id/employees/:employeeId/lines", "gnubok_add_payslip_line"]),
  "PATCH /api/salary/runs/:id/lines/:lineId": _covered([f"PATCH {_V}/salary-runs/:id/lines/:lineId", "gnubok_update_payslip_line"]),
  "DELETE /api/salary/runs/:id/lines/:lineId": _covered([f"DELETE {_V}/salary-runs/:id/lines/:lineId", "gnubok_delete_payslip_line"]),
  "POST /api/salary/vacation-liability/reconcile": _covered(
    [f"POST {_V}/salary/vacation-liability/reconcile"],
    "stäm av semesterlöneskuld per datum; MCP tool not yet (needs a staged pending type)",
  ),
  "POST /api/salary/vacation-liability/method": _gap(
    "P3",
    "switch how the semesterlöneskuld is booked, with the catch-up verifikat: dashboard only; v1 GET /salary/settings does not show it yet",
  ),
  # Staged operations (Granskning)
  # The Anpassa page's package switch: stages enable_package or disable_package; approval is the commit door below.
  "POST /api/packages/:packageId": _covered(
    [
      f"POST {_V}/packages/:packageId/enable",
      f"POST {_V}/packages/:packageId/disable",
      "gnubok_enable_package",
      "gnubok_disable_package",
    ]
  ),
  # Rules for automatic booking (grants, lib/grants): Att göra's "Bokfört enligt regel".
  "POST /api/grants/:id/revoke": _gap(
    "P2", "stage revoke_grant for a rule for automatic booking; agents see the rules and their postings in the briefing but cannot stage a revoke yet"
  ),
  "POST /api/grants/review": _gap("P3", "mark postings a rule let through as reviewed; the briefing lists them"),
  "POST /api/grants/pause": _ui_only(
    "switches the company's rules for automatic booking off and on: switching them back on hands posting authority to agents, so a person does it in the browser"
  ),
  "POST /api/pending-operations/:id/commit": _covered([f"POST {_V}/pending-operations/:id/approve", "gnubok_approve_pending_operation"]),
  "POST /api/pending-operations/:id/reject": _covered([f"POST {_V}/pending-operations/:id/reject", "gnubok_reject_pending_operation"]),
  "POST /api/pending-operations/bulk-commit": _covered(
    [f"POST {_V}/pending-operations/:id/approve", "gnubok_approve_pending_operation"],
    "one at a time",
  ),
  "POST /api/pending-operations/bulk-reject": _covered(
    [f"POST {_V}/pending-operations/:id/reject", "gnubok_reject_pending_operation"],
    "one at a time",
  ),
  "PATCH /api/pending-operations/:id/items": _ui_only(
    "taking invoices out of the daily collections batch in the review dialog; only a person approves that batch, in the browser",
  ),
  # Counterparts (parties)
  "POST /api/parties/:id/enrich": _gap("P3", "SCB registry enrichment"),
  "POST /api/parties/aliases": _gap("P3"),
  "POST /api/parties/decide": _gap("P3"),
  "POST /api/parties/decide/undo": _gap("P3"),
  "POST /api/parties/merge": _gap("P3"),
  "POST /api/parties/merge/undo": _gap("P3"),
  "POST /api/parties/promote": _gap("P3"),
  "POST /api/parties/promote/undo": _gap("P3"),
  "POST /api/parties/resolver/run": _gap("P3"),
  "POST /api/parties/suggest": _gap("P3"),
  # Assistant, skills, knowledge
  "POST /api/agent/ask": _ui_only(_ASSISTANT),
  "POST /api/agent/invoke": _ui_only(_ASSISTANT),
  "POST /api/agent/feedback": _ui_only(_ASSISTANT),
  "PATCH /api/agent/conversations/:id": _ui_only(_ASSISTANT),
  "POST /api/agent/conversations/:id/reject-pending": _ui_only(_ASSISTANT),
  "POST /api/agent/categorize": _covered(["gnubok_suggest_categories"]),
  "POST /api/agent/categorize/outcome": _machine("machine endpoint: calibration telemetry"),
  "POST /api/agent/memory": _covered(["gnubok_remember_fact"]),
  "PATCH /api/agent/memory/:id": _covered(["gnubok_forget_fact"], "dismiss only; edit and pin have no API"),
  "POST /api/questions/:id/answer": _covered(["gnubok_remember_fact"], "the answer is a saved fact that names the question (answers_question_id)"),
  "POST /api/questions/:id/close": _covered(["gnubok_close_question"]),
  "POST /api/questions/:id/reopen": _ui_only("the page's own undo: the person who answered in the app takes the answer back within ten minutes"),
  "PATCH /api/agents/knowledge": _gap("P3", "attach knowledge packs to an agent"),
  "POST /api/agents/community/feedback": _ui_only("community upvote by a person"),
  # Community review is Fortknox staff moderating the shared instruction
  # library, not a company capability; an agent must not approve its own text.
  "POST /api/community/items/:slug/approve": _ui_only("staff review of a community item: reviewers only"),
  "POST /api/community/submissions/:id/approve": _ui_only("staff review of a community submission: reviewers only"),
  "POST /api/community/submissions/:id/send-back": _ui_only("staff review of a community submission: reviewers only"),
  "POST /api/skills": _covered(["gnubok_create_skill"]),
  "PATCH /api/skills/:id": _covered(
    ["gnubok_create_skill"], "edit via company_skill_id, back to draft; sharing and adding a draft stay in the app: adding is the person's own check"
  ),
  "DELETE /api/skills/:id": _covered(["gnubok_create_skill"], "delete: true, the company's own private items only"),
  # Machine endpoints: crons, webhooks, connector proxies
  "POST /api/webhooks/peppol/qvalia": _machine(_WEBHOOK),
  "POST /api/webhooks/kivra": _machine(_WEBHOOK),
  "POST /api/webhooks/billo": _machine(_WEBHOOK),
  "POST /api/extensions/woocommerce/callback": _machine(_WEBHOOK),
  "POST /api/connector/sync": _machine("machine endpoint: self-hosted entitlement sync trigger (operator)"),
  "PUT /api/storage/:path*": _machine("machine endpoint: signed-URL storage proxy that MCP document uploads PUT bytes to"),
  # Extension routes (dispatched by /api/extensions/ext/[...path])
  # enable-banking
  "POST /api/extensions/ext/enable-banking/connect": _covered(
    ["gnubok_connect_bank"], "returns the browser consent link; BankID consent itself is browser-only"
  ),
  "POST /api/extensions/ext/enable-banking/attach": _ui_only("reuse another company's bank consent session, then pick accounts in the browser"),
  "POST /api/extensions/ext/enable-banking/sync": _covered([f"POST {_V}/bank-connections/:connectionId/sync", "gnubok_sync_bank"]),
  "PATCH /api/extensions/ext/enable-banking/accounts": _gap(
    "P3",
    "choose which connected bank accounts sync; their ledger accounts have a door since crm#1663 (POST /cash-accounts/change-ledgers, gnubok_change_bank_ledgers)",
  ),
  "DELETE /api/extensions/ext/enable-banking/disconnect": _gap("P3"),
  # email
  "POST /api/extensions/ext/email/sending-domain": _gap("P3", "custom sending domain"),
  "POST /api/extensions/ext/email/sending-domain/verify": _gap("P3"),
  "PATCH /api/extensions/ext/email/sending-domain": _gap("P3"),
  "DELETE /api/extensions/ext/email/sending-domain": _gap("P3"),
  "POST /api/extensions/ext/email/delivery-status": _machine(_WEBHOOK),
  # arcim-migration
  "POST /api/extensions/ext/arcim-migration/connect": _covered(["gnubok_connect_migration"], "returns the connect card; the wizard runs in the browser"),
  "POST /api/extensions/ext/arcim-migration/submit-token": _ui_only("enters a third-party system credential"),
  "POST /api/extensions/ext/arcim-migration/migration-jobs": _gap("P3", "migration wizard steps run in the browser after gnubok_connect_migration"),
  "POST /api/extensions/ext/arcim-migration/migration-jobs/run": _gap("P3"),
  "POST /api/extensions/ext/arcim-migration/migration-jobs/retry": _gap("P3"),
  "POST /api/extensions/ext/arcim-migration/migration-jobs/accept": _gap("P3", "finish a reviewed import with the records it could not complete"),
  "POST /api/extensions/ext/arcim-migration/invoice-completion/retry": _gap("P3"),
  "POST /api/extensions/ext/arcim-migration/deduction-backfill": _gap(
    "P3", "post-migration ROT/RUT step: reads buyers' personnummer and books vouchers; no API client has asked (crm#1144)"
  ),
  "PUT /api/extensions/ext/arcim-migration/fortnox-topup": _gap(
    "P3",
    "switch the nightly top-up from Fortnox of the imported years on or off; no door (a client with a key appends a SIE file itself through POST /imports/sie with onExistingPeriod append)",
  ),
  "POST /api/extensions/ext/arcim-migration/import-sie": _gap("P3"),
  "POST /api/extensions/ext/arcim-migration/migrate": _gap("P3"),
  "POST /api/extensions/ext/arcim-migration/reconcile": _gap("P3"),
  "POST /api/extensions/ext/arcim-migration/import-documents": _gap("P3"),
  "POST /api/extensions/ext/arcim-migration/accept": _gap("P3"),
  "DELETE /api/extensions/ext/arcim-migration/disconnect": _gap("P3"),
  # tic (BankID identity)
  "POST /api/extensions/ext/tic/bankid/start": _ui_only("BankID flow"),
  "POST /api/extensions/ext/tic/bankid/poll": _ui_only("BankID flow"),
  "POST /api/extensions/ext/tic/bankid/complete": _ui_only("BankID flow"),
  "POST /api/extensions/ext/tic/bankid/cancel": _ui_only("BankID flow"),
  "POST /api/extensions/ext/tic/bankid/link": _ui_only("links a BankID identity to the logged-in person"),
  "POST /api/extensions/ext/tic/bankid/unlink": _ui_only("unlinks a BankID identity from the logged-in person"),
  "POST /api/extensions/ext/tic/lookup": _covered(
    [f"POST {_V}/company-lookup", "gnubok_lookup_company"], "read-only registry lookup, a POST so the org number stays out of the URL"
  ),
  # mcp-server
  "POST /api/extensions/ext/mcp-server/mcp": _machine("machine endpoint: the MCP door itself"),
  "DELETE /api/extensions/ext/mcp-server/mcp": _machine("machine endpoint: the MCP door itself"),
  # cloud-backup
  "POST /api/extensions/ext/cloud-backup/connect": _ui_only(_OAUTH_CONNECT),
  "POST /api/extensions/ext/cloud-backup/disconnect": _gap("P3"),
  "PUT /api/extensions/ext/cloud-backup/schedule": _gap("P3"),
  "POST /api/extensions/ext/cloud-backup/sync": _gap("P3"),
  # skatteverket
  "POST /api/extensions/ext/skatteverket/disconnect": _gap("P3", "connect is covered by gnubok_connect_skatteverket"),
  "POST /api/extensions/ext/skatteverket/system-connection/verify": _ui_only("Skatteverket system/ombud connection setup via the e-tjänst"),
  "POST /api/extensions/ext/skatteverket/system-connection/deeplink": _ui_only("Skatteverket system/ombud connection setup via the e-tjänst"),
  "DELETE /api/extensions/ext/skatteverket/system-connection": _ui_only("Skatteverket system/ombud connection setup via the e-tjänst"),
  "POST /api/extensions/ext/skatteverket/declaration/validate": _covered(["gnubok_vat_declaration_validate"]),
  "POST /api/extensions/ext/skatteverket/declaration/draft": _covered(
    ["gnubok_vat_declaration_submit"], "submit saves the draft and locks it for signing in one step"
  ),
  "DELETE /api/extensions/ext/skatteverket/declaration/draft": _gap("P3"),
  "PUT /api/extensions/ext/skatteverket/declaration/lock": _covered(
    ["gnubok_vat_declaration_submit"], "submit saves the draft and locks it for signing in one step"
  ),
  "DELETE /api/extensions/ext/skatteverket/declaration/lock": _gap("P3", "unlock a declaration awaiting signature"),
  "POST /api/extensions/ext/skatteverket/declaration/submit": _covered(["gnubok_vat_declaration_submit"]),
  "POST /api/extensions/ext/skatteverket/agi/submit": _covered(["gnubok_agi_submit"]),
  "POST /api/extensions/ext/skatteverket/agi/send-for-signing": _covered(["gnubok_agi_submit"]),
  "POST /api/extensions/ext/skatteverket/agi/lasUpp": _gap("P3", "unlock an AGI awaiting signature"),
  "POST /api/extensions/ext/skatteverket/agi/granskningsunderlag": _covered(
    ["gnubok_agi_submit"],
    "step 2 of the chain (the signing link, with the period locked): the tool's approval runs both steps (submitAgiChain), never step 2 alone",
  ),
  "POST /api/extensions/ext/skatteverket/skattekonto/sync": _covered([f"POST {_V}/skattekonto/sync"]),
  "POST /api/extensions/ext/skatteverket/skattekonto/transaktioner/bokfor-batch": _covered(["gnubok_book_skattekonto_rows"]),
  "POST /api/extensions/ext/skatteverket/skattekonto/transaktioner/:id/bokfor": _covered(["gnubok_book_skattekonto_row"]),
  "POST /api/extensions/ext/skatteverket/skattekonto/transaktioner/:id/match": _covered(["gnubok_reconcile_match"]),
  "POST /api/extensions/ext/skatteverket/skattekonto/transaktioner/group-match-candidates": _covered(
    ["gnubok_query_journal", "gnubok_reconcile_match"],
    "read helper for the match dialog: find the verifikat by its 1630 amount, then link the rows as one pair",
  ),
  "PATCH /api/extensions/ext/skatteverket/skattekonto/transaktioner/:id/ignore": _covered(
    [f"POST {_V}/reconciliation/accounts/:accountKey/items/:itemId/ignore"],
    "with accountKey=skattekonto",
  ),
  # invoice-inbox (Underlag)
  "POST /api/extensions/ext/invoice-inbox/upload": _covered([f"POST {_V}/inbox-items", "gnubok_upload_document"]),
  "POST /api/extensions/ext/invoice-inbox/upload/create": _covered(["gnubok_create_document_upload"]),
  "POST /api/extensions/ext/invoice-inbox/upload/complete": _covered(["gnubok_complete_document_upload"]),
  "PATCH /api/extensions/ext/invoice-inbox/items/:id/fields": _covered([f"PATCH {_V}/inbox-items/:id", "gnubok_set_inbox_extracted_data"]),
  "PUT /api/extensions/ext/invoice-inbox/items/:id/purchase-category": _covered(
    [f"PUT {_V}/inbox-items/:id/purchase-category", "gnubok_set_inbox_purchase_category"]
  ),
  "POST /api/extensions/ext/invoice-inbox/items/:id/match-transaction": _covered(
    [f"POST {_V}/inbox-items/:id/match-transaction", "gnubok_attach_document_to_transaction"]
  ),
  "POST /api/extensions/ext/invoice-inbox/items/:id/unmatch-transaction": _covered(
    [f"POST {_V}/inbox-items/:id/unmatch-transaction", "gnubok_unmatch_inbox_item_transaction"]
  ),
  "POST /api/extensions/ext/invoice-inbox/items/:id/retry-extraction": _gap("P3"),
  "POST /api/extensions/ext/invoice-inbox/items/:id/convert": _covered([f"POST {_V}/inbox-items/:id/convert", "gnubok_create_supplier_invoice_from_inbox"]),
  "POST /api/inkorg/items/:id/register-and-settle": _covered(
    [f"POST {_V}/inbox-items/:id/convert", f"POST {_V}/transactions/:id/match-supplier-invoice"],
    "the Inkorg runs the two in one request; a machine calls them in turn",
  ),
  "POST /api/inkorg/items/:id/book": _covered(
    [f"POST {_V}/inbox-items/:id/convert", f"POST {_V}/transactions/:id/match-supplier-invoice", "gnubok_bulk_book_inbox_items"],
    "the Inkorg plans the booking on the server and runs the doors in one request; a machine plans its own and calls them",
  ),
  "POST /api/inkorg/items/:id/companion": _covered(
    [f"POST {_V}/inbox-items/:id/match-transaction", "gnubok_link_document_to_voucher"],
    "the receipt that came with an invoice lands on the invoice's booking: matched to its booked bank row, or its document linked to the verifikat",
  ),
  # The company's own supplier portals: where a supplier keeps its invoices
  # behind a login. Kvittojakten's worklist reads them (portal, next_step);
  # no machine door adds or changes one yet.
  "POST /api/inkorg/portals": _gap("P3", "add a supplier portal from a purchase (read back through gnubok_receipt_hunt_worklist portal)"),
  "PATCH /api/inkorg/portals/:id": _gap("P3"),
  "DELETE /api/inkorg/portals/:id": _gap("P3"),
  "POST /api/extensions/ext/invoice-inbox/items/:id/book-direct": _covered(
    ["gnubok_bulk_book_inbox_items"], "batch of one; items without a matched bank row have no API"
  ),
  "POST /api/extensions/ext/invoice-inbox/items/:id/suggest-booking": _covered(["gnubok_suggest_categories"]),
  "POST /api/extensions/ext/invoice-inbox/items/bulk-book": _covered(["gnubok_bulk_book_inbox_items"]),
  "DELETE /api/extensions/ext/invoice-inbox/items/:id": _covered([f"DELETE {_V}/inbox-items/:id", "gnubok_delete_inbox_item"]),
  "POST /api/inkorg/items/remove": _covered(
    [f"DELETE {_V}/inbox-items/:id", "gnubok_delete_inbox_item"], "one call per item; the batch is the same removal in a loop"
  ),
  "POST /api/inkorg/items/restore": _covered([f"POST {_V}/inbox-items/:id/restore"], "no MCP tool yet: a person puts an item back from Senast borttagna"),
  "POST /api/extensions/ext/invoice-inbox/inbox/previous/stop": _gap("P3", "stop an earlier inbox address a rename kept (crm#1209), like rotate"),
  "POST /api/extensions/ext/invoice-inbox/inbox/rotate": _gap("P3", "rotate the inbound e-mail address"),
  "POST /api/extensions/ext/invoice-inbox/inbound": _machine(_WEBHOOK),
  # mail (Gmail receipt hunt). Searching a mailbox stays a press by a
  # signed-in person: Google approved gmail.readonly for that trigger, not
  # for an API key or an agent, and the nightly cron never searches mail.
  "POST /api/extensions/ext/mail/oauth/start": _ui_only(_OAUTH_CONNECT),
  "DELETE /api/extensions/ext/mail/connections": _gap("P3"),
  "POST /api/receipt-hunt/run": _ui_only(
    "mailbox search a signed-in person starts: the Gmail scope was approved for that trigger, not for API keys or agents",
  ),
  # stripe (payments integration, not billing)
  "POST /api/extensions/ext/stripe/connect": _ui_only(_OAUTH_CONNECT),
  "DELETE /api/extensions/ext/stripe/disconnect": _gap("P3"),
  "POST /api/extensions/ext/stripe/sync": _gap("P3", _EXT_SYNC),
  "POST /api/extensions/ext/stripe/backfill": _covered(["gnubok_backfill_feed"]),
  "POST /api/extensions/ext/stripe/transaction-sync": _gap("P3", _EXT_SYNC_SWITCH),
  # whatsapp-inbox
  "POST /api/extensions/ext/whatsapp-inbox/webhook": _machine(_WEBHOOK),
  "POST /api/extensions/ext/whatsapp-inbox/link/start": _ui_only("links the logged-in person's own WhatsApp number"),
  "POST /api/extensions/ext/whatsapp-inbox/link/revoke": _ui_only("links the logged-in person's own WhatsApp number"),
  "POST /api/extensions/ext/whatsapp-inbox/link/unmute": _ui_only("links the logged-in person's own WhatsApp number"),
  "POST /api/extensions/ext/whatsapp-inbox/link/default-company": _ui_only("links the logged-in person's own WhatsApp number"),
  # woocommerce
  "POST /api/extensions/ext/woocommerce/connect": _ui_only(_OAUTH_CONNECT),
  "POST /api/extensions/ext/woocommerce/manual-connect": _ui_only("enters a third-party store credential"),
  "POST /api/extensions/ext/woocommerce/verify-store": _ui_only(
    "finishes the store authorization in the browser: the person types what only the store admin shows"
  ),
  "DELETE /api/extensions/ext/woocommerce/disconnect": _gap("P3"),
  "POST /api/extensions/ext/woocommerce/sync": _gap("P3", _EXT_SYNC),
  "POST /api/extensions/ext/woocommerce/backfill": _covered(["gnubok_backfill_feed"]),
  "POST /api/extensions/ext/woocommerce/transaction-sync": _gap("P3", _EXT_SYNC_SWITCH),
  # shopify
  "POST /api/extensions/ext/shopify/connect": _ui_only(_OAUTH_CONNECT),
  "DELETE /api/extensions/ext/shopify/disconnect": _gap("P3"),
  "POST /api/extensions/ext/shopify/sync": _gap("P3", _EXT_SYNC),
  "POST /api/extensions/ext/shopify/backfill": _covered(["gnubok_backfill_feed"]),
  "POST /api/extensions/ext/shopify/transaction-sync": _gap("P3", _EXT_SYNC_SWITCH),
  # zettle
  "POST /api/extensions/ext/zettle/connect": _ui_only(_OAUTH_CONNECT),
  "DELETE /api/extensions/ext/zettle/disconnect": _gap("P3"),
  "POST /api/extensions/ext/zettle/sync": _gap("P3", _EXT_SYNC),
  "POST /api/extensions/ext/zettle/backfill": _covered(["gnubok_backfill_feed"]),
  "POST /api/extensions/ext/zettle/transaction-sync": _gap("P3", _EXT_SYNC_SWITCH),
}

GAP_CEILING = 161
"""The exact number of 'gap' entries today. Covering a gap means lowering this; adding one means raising it in the same diff, visibly."""

_READ = "writes nothing: a page's read whose arguments travel in the body"

PAGE_ROUTES: dict[str, str] = {
  "POST /api/auth/callback": "the post-login step of the web callback",
  "POST /api/auth/session-gate": "the gate of a page navigation",
  "POST /api/select-company": "the /select-company page's decision for the logged-in person",
  "POST /api/company/new/context": "the add-a-company journey's team, before the company exists",
  "POST /api/company/profile/refresh": "Accounted's server action behind the refresh button of Bolagsuppgifter",
  "POST /api/reports/archive-download": "a signed link that lets the browser stream an archive a GET route serves",
  "POST /api/invoices/editor/cash-voucher-preview": _PREVIEW,
  "POST /api/invoices/editor/credit-note-voucher-preview": _PREVIEW,
  "POST /api/invoices/editor/voucher-preview": _PREVIEW,
  "POST /api/invoices/payment-proposal": _PREVIEW,
  "POST /api/invoices/send-proposal": _PREVIEW,
  "POST /api/transactions/invoice-references": _READ,
  "POST /api/transactions/invoices-by-id": _READ,
  "POST /api/transactions/invoices-for-paste": _READ,
  "POST /api/transactions/paid-invoice-ids": _READ,
  "POST /api/transactions/paid-supplier-invoice-ids": _READ,
  "POST /api/transactions/potential-matches": _READ,
  "POST /api/transactions/salary-run-payouts": _READ,
  "POST /api/transactions/underlag-status-reads": _READ,
  "PUT /api/storage/v1/object/upload/sign/documents/:key*": "the signed upload of a document's bytes (Supabase storage in Accounted)",
  "PUT /api/storage/v1/object/upload/sign/sie-files/:key*": "the signed upload of a SIE file's bytes (Supabase storage in Accounted)",
}
"""Fortknox's own write-method routes, and why none needs a public door: what Accounted's pages and server actions do without an API route,
so its manifest never listed them."""
