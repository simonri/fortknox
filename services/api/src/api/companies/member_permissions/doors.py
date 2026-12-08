"""Doors: which permission (catalog.py) each way into a company's data needs, what kind of change it makes, and whether
it can stage (port of src/lib/permissions/doors.ts).

  effect
    ledger        creates or changes bookkeeping: vouchers, invoices sent, payments, filings, periods
    record        registers and settings: customers, articles, accounts, dimensions, employees, company settings,
                  members
    housekeeping  changes no books: uploads, bank sync, agent memory, feedback, previews kept, links between documents
    read          reads, and POSTs that only compute or preview
  stageable       the door can hand the write to a person as a pending operation instead of committing it

decide.py reads the class: a person needs the permission; an agent at `propose` reads and keeps house freely, stages
ledger and record writes where the door can stage and is refused where it cannot.

The doors, each classified exactly once (tests/tenancy/test_permission_doors.py fails on an unclassified door and on a
stale entry):
  - session routes: SESSION_DOOR_RULES, by path prefix and method, the longest match winning;
  - operations (the operations registry): their API scope's default, or an entry in OPERATION_DOORS; their v1
    endpoint, generated MCP tool and pending type at approval follow the operation;
  - hand-written v1 endpoints: their scope's default, or V1_DOORS;
  - pending types no operation stages: PENDING_TYPE_DOORS;
  - hand-written MCP tools: classified inside the MCP integration, from the same scope defaults, since core never
    imports an integration.

A door no company permission governs (a person's own account, a byrå's team, a link authenticated by its token, an
approval decided per staged operation) is an OutsideDoor with its reason.

Keys are spelled as Accounted spells them: its session route keys keep the `/api` prefix (a caller matching a Fortknox
request passes `/api` + the Fortknox path, which is Accounted's path minus `/api`), as in
api.companies.modules.package_doors.

Pure data and matchers, no server imports, like api.companies.modules.package_doors: every door may read it on every
request.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, Protocol, TypeGuard

from api.companies.member_permissions.catalog import Permission

type DoorEffect = Literal["ledger", "record", "housekeeping", "read"]


@dataclass(frozen=True, slots=True)
class DoorClass:
  # What a person needs, and the permission whose mandate an agent acts at.
  permission: Permission
  effect: DoorEffect
  stageable: bool
  # A second permission that opens the same door: invoicing reads, which the bookkeeper and the invoicer both make.
  or_permission: Permission | None = None


# Why no company permission governs a door:
#   personal     the person's own account, preferences, consent or chat
#   team         the byrå's own team, brand and client list
#   link         a link authenticated by its token (signatory, attester, signer)
#   platform     the operators' staff review
#   new-company  creating a company, before any membership exists
#   approval     approving or rejecting a staged operation: decided per operation by its pending type
#                (pending_type_door)
#   public       no tenant data at all
#   bridge       carries another tool, whose own door is decided
type OutsideReason = Literal["personal", "team", "link", "platform", "new-company", "approval", "public", "bridge"]


@dataclass(frozen=True, slots=True)
class OutsideDoor:
  outside: OutsideReason


type DoorRule = DoorClass | OutsideDoor


@dataclass(frozen=True, slots=True)
class DoorSpec:
  """A door class before its staging is known: the scope defaults and the override tables."""

  permission: Permission
  effect: DoorEffect
  or_permission: Permission | None = None


def is_outside_door(rule: DoorRule | DoorSpec | OutsideDoor) -> TypeGuard[OutsideDoor]:
  return isinstance(rule, OutsideDoor)


def _spec(permission: Permission, effect: DoorEffect, or_permission: Permission | None = None) -> DoorSpec:
  return DoorSpec(permission, effect, or_permission)


def _with_staging(spec: DoorSpec, stageable: bool) -> DoorClass:
  return DoorClass(spec.permission, spec.effect, stageable, spec.or_permission)


# -- The door classes in use ------------------------------------------------------------------------------------------

_READ = _spec("bookkeeping.read", "read")
# Anyone who reads the books may do it: the assistant, billing, a viewer's own bank sync.
_READER_HOUSE = _spec("bookkeeping.read", "housekeeping")
_BOOK = _spec("bookkeeping.write", "ledger")
_BOOK_RECORD = _spec("bookkeeping.write", "record")
_BOOK_HOUSE = _spec("bookkeeping.write", "housekeeping")
_INVOICING = _spec("invoicing", "ledger")
_INVOICING_RECORD = _spec("invoicing", "record")
_INVOICING_READ = _spec("bookkeeping.read", "read", "invoicing")
_PAYMENTS = _spec("payments.prepare", "ledger")
_PAYMENTS_RECORD = _spec("payments.prepare", "record")
_PAYMENTS_READ = _spec("payments.prepare", "read")
_PAYROLL = _spec("payroll.write", "ledger")
_PAYROLL_RECORD = _spec("payroll.write", "record")
_PAYROLL_HOUSE = _spec("payroll.write", "housekeeping")
_PAYROLL_READ = _spec("payroll.read", "read")
_TAX = _spec("tax.prepare", "ledger")
_TAX_RECORD = _spec("tax.prepare", "record")
_PERIODS = _spec("periods", "ledger")
_PERIODS_RECORD = _spec("periods", "record")
_SETTINGS = _spec("settings", "record")
_SETTINGS_LEDGER = _spec("settings", "ledger")
_MEMBERS = _spec("members", "record")
_CONNECT = _spec("agents.connect", "housekeeping")
_AUTONOMY = _spec("agents.autonomy", "record")

DOOR_SPECS: Mapping[str, DoorSpec] = MappingProxyType(
  {
    "READ": _READ,
    "READER_HOUSE": _READER_HOUSE,
    "BOOK": _BOOK,
    "BOOK_RECORD": _BOOK_RECORD,
    "BOOK_HOUSE": _BOOK_HOUSE,
    "INVOICING": _INVOICING,
    "INVOICING_RECORD": _INVOICING_RECORD,
    "INVOICING_READ": _INVOICING_READ,
    "PAYMENTS": _PAYMENTS,
    "PAYMENTS_RECORD": _PAYMENTS_RECORD,
    "PAYROLL": _PAYROLL,
    "PAYROLL_RECORD": _PAYROLL_RECORD,
    "PAYROLL_HOUSE": _PAYROLL_HOUSE,
    "PAYROLL_READ": _PAYROLL_READ,
    "TAX": _TAX,
    "PERIODS": _PERIODS,
    "SETTINGS": _SETTINGS,
    "MEMBERS": _MEMBERS,
    "AUTONOMY": _AUTONOMY,
    "CONNECT": _CONNECT,
  }
)
"""The classes, for the MCP integration's override table."""

# The TS's camelCase newCompany is new_company here; the reason it carries stays "new-company".
OUTSIDE: Mapping[str, OutsideDoor] = MappingProxyType(
  {
    "personal": OutsideDoor("personal"),
    "team": OutsideDoor("team"),
    "link": OutsideDoor("link"),
    "platform": OutsideDoor("platform"),
    "new_company": OutsideDoor("new-company"),
    "approval": OutsideDoor("approval"),
    "public": OutsideDoor("public"),
    "bridge": OutsideDoor("bridge"),
  }
)

# -- API scopes: the default door of an MCP tool, v1 endpoint or operation ---------------------------------------------

# The door a scope's tools and endpoints default to. A read of a write scope (GET /webhooks under webhooks:manage) keeps
# the permission and reads. None: no default, the door is decided elsewhere (approving decides per staged operation).
#
# The role ceiling holds through these defaults: a viewer's preset covers exactly the read scopes and an invoicer's
# exactly INVOICER_API_SCOPES, as cap_scopes_for_role caps them (tests/tenancy/test_permission_presets.py).
#
# Keyed by every scope of the pinned scope catalogue (src/lib/auth/scope-catalog.ts at f55bc8614), which the TS's
# Record<ApiKeyScope, ...> checked at compile time; a test checks it against api.api_keys.scope_catalog.
SCOPE_DOORS: Mapping[str, DoorSpec | None] = MappingProxyType(
  {
    "transactions:read": _READ,
    "transactions:write": _BOOK,
    "customers:read": _INVOICING_READ,
    "customers:write": _INVOICING_RECORD,
    "articles:read": _INVOICING_READ,
    "articles:write": _INVOICING_RECORD,
    "invoices:read": _INVOICING_READ,
    # Creating and editing a draft is invoicing, as the write scope it narrows.
    "invoices:draft": _INVOICING,
    "invoices:write": _INVOICING,
    "suppliers:read": _READ,
    # Registering a supplier invoice that posts nothing, as the write scope it narrows.
    "suppliers:register": _BOOK,
    "suppliers:write": _BOOK,
    "reports:read": _READ,
    # The dimension registry: a read of the books, as under reports:read. The
    # invoicer role stays without it (no dimension page or route in its area).
    "dimensions:read": _READ,
    "bookkeeping:write": _BOOK,
    "payroll:read": _PAYROLL_READ,
    "payroll:write": _PAYROLL,
    "companies:read": _READ,
    "companies:write": _SETTINGS,
    "events:read": _READ,
    # Webhook subscriptions are an integration's own plumbing: any member
    # manages them today, and they change no books.
    "webhooks:manage": _BOOK_HOUSE,
    # Minting a non-human principal and its keys grants access: owner and admin only.
    "service_accounts:manage": _MEMBERS,
    "operations:read": _READ,
    "documents:read": _READ,
    "documents:write": _BOOK_HOUSE,
    "compliance:read": _READ,
    "skatteverket:write": _TAX,
    "agent:read": _READ,
    "agent:write": _BOOK_HOUSE,
    "pending_operations:read": _READ,
    "pending_operations:approve": None,
    "reconciliation:read": _READ,
    "reconciliation:write": _BOOK_RECORD,
    "reconciliation:signoff": _BOOK_RECORD,
    # The liquidity forecast's rows: planning data no verifikat reads, written
    # directly over v1 and MCP, never staged (decision 2026-10-28).
    "forecast:write": _BOOK_HOUSE,
    # The accounting firm's recurring tasks for a client: its planning, never
    # bookkeeping, written directly over v1 and MCP (#4166).
    "tasks:write": _BOOK_HOUSE,
  }
)


def is_api_key_scope(value: str | None) -> bool:
  """A scope of the pinned catalogue. SCOPE_DOORS is keyed by exactly those (the TS read API_KEY_SCOPES, the same set at
  the pin), so this stays right while api.api_keys.scope_catalog lags it."""
  return isinstance(value, str) and value in SCOPE_DOORS


def scope_door_spec(scope: str, read: bool) -> DoorSpec | None:
  """A scope's default door spec; a read keeps the scope's permission and reads."""
  base = SCOPE_DOORS.get(scope)
  if not base:
    return None
  return _spec(base.permission, "read", base.or_permission) if read else base


# -- Operations (the operations registry) ------------------------------------------------------------------------------


class OperationMcpLike(Protocol):
  # The operation's staging binding; None where the TS's `stage` was undefined.
  @property
  def stage(self) -> object | None: ...


class OperationLike(Protocol):
  """The fields of an operation the door reads; the registry's operations satisfy it."""

  @property
  def id(self) -> str: ...

  @property
  def kind(self) -> Literal["read", "write"]: ...

  @property
  def scope(self) -> str: ...

  @property
  def mcp(self) -> OperationMcpLike | None: ...


# Operations whose scope's default door is too coarse. Every key names a live operation.
OPERATION_DOORS: Mapping[str, DoorSpec] = MappingProxyType(
  {
    # The annual report and its signatures: bokslut.
    "arsredovisning.create-version": _PERIODS,
    "arsredovisning.request-signatures": _PERIODS,
    "arsredovisning.add-signatory": _PERIODS_RECORD,
    "arsredovisning.remove-signatory": _PERIODS_RECORD,
    "arsredovisning.record-signature": _PERIODS_RECORD,
    "arsredovisning.update-compliance": _PERIODS_RECORD,
    "arsredovisning.update-narrative": _PERIODS_RECORD,
    # Fiscal years: opening, closing, reopening, deleting.
    "fiscal-periods.create": _PERIODS,
    "fiscal-periods.update": _PERIODS,
    "fiscal-periods.delete": _PERIODS,
    "fiscal-periods.close-external": _PERIODS,
    "fiscal-periods.reopen-external": _PERIODS,
    "fiscal-periods.unlock": _PERIODS,
    "settings.update-bookkeeping-lock": _PERIODS,
    # Registers of the books.
    "accounts.activate": _BOOK_RECORD,
    "accounts.create": _BOOK_RECORD,
    "accounts.deactivate": _BOOK_RECORD,
    "accounts.delete": _BOOK_RECORD,
    "accounts.update": _BOOK_RECORD,
    "dimensions.create": _BOOK_RECORD,
    "dimensions.update": _BOOK_RECORD,
    "dimensions.delete": _BOOK_RECORD,
    "dimension-rules.create": _BOOK_RECORD,
    "dimension-rules.update": _BOOK_RECORD,
    "dimension-rules.delete": _BOOK_RECORD,
    # A learned booking rule, as the session routes /api/rules and
    # /api/settings/counterparty-templates classify it.
    "counterparty-templates.rename": _BOOK_RECORD,
    "counterparty-templates.update": _BOOK_RECORD,
    # Budgets (accounted#134): planning data beside the books, never a
    # verifikat, so a register write; staged at low risk over MCP. Their reads
    # (budgets.list, budgets.get, reports.budget-vs-actual) keep the
    # reports:read default.
    "budgets.create": _BOOK_RECORD,
    "budgets.update": _BOOK_RECORD,
    "budgets.delete": _BOOK_RECORD,
    "budgets.lines.upsert": _BOOK_RECORD,
    "budgets.copy-actuals": _BOOK_RECORD,
    "budgets.spread": _BOOK_RECORD,
    # The file import writes the budget like the grid save; its dry run (the
    # v1 preview) is the same operation's.
    "budgets.import": _BOOK_RECORD,
    "suppliers.create": _BOOK_RECORD,
    "suppliers.update": _BOOK_RECORD,
    "suppliers.archive": _BOOK_RECORD,
    # companies:write operations a member does in the app today (requireWrite
    # routes): cash accounts, the till and Peppol registration.
    "cash-accounts.create": _BOOK_RECORD,
    "cash-accounts.update": _BOOK_RECORD,
    "cash-accounts.set-primary": _BOOK_RECORD,
    "pos-sales.connect": _BOOK_RECORD,
    "pos-sales.disconnect": _BOOK_RECORD,
    "pos-sales.update-settings": _BOOK_RECORD,
    "peppol.register": _BOOK_RECORD,
    "peppol.request-access": _BOOK_RECORD,
    # Payroll registers.
    "employees.benefits.create": _PAYROLL_RECORD,
    "employees.benefits.update": _PAYROLL_RECORD,
    "employees.benefits.delete": _PAYROLL_RECORD,
    "employees.delete": _PAYROLL_RECORD,
    "employees.recurring-lines.create": _PAYROLL_RECORD,
    "employees.recurring-lines.update": _PAYROLL_RECORD,
    "employees.recurring-lines.delete": _PAYROLL_RECORD,
    "employees.worked-days.upsert": _PAYROLL_RECORD,
    "employees.worked-days.delete": _PAYROLL_RECORD,
    # Filings and moms.
    "agi-filings.mark": _TAX,
    # A tick on a reminder, or its removal, changes no books, like the
    # dashboard's /api/deadlines.
    "deadlines.complete": _BOOK_HOUSE,
    "deadlines.delete": _BOOK_HOUSE,
    "vat-filings.mark": _TAX,
    "vat-filings.unmark": _TAX,
    "vat-check-reviews.mark": _TAX_RECORD,
    # Changes what the momsdeklaration reads, so the same door as filing it.
    "vat-momsredovisning-marks.mark": _TAX,
    "vat-momsredovisning-marks.withdraw": _TAX,
    "vat.book-settlement": _TAX,
    # Money out of the company's bank: prepared, approved, signed elsewhere.
    "payment-orders.prepare": _PAYMENTS,
    "payment-orders.approve": _PAYMENTS,
    "payment-orders.unapprove": _PAYMENTS,
    "payment-orders.cancel": _PAYMENTS,
    "payments.verification-start": _PAYMENTS,
    "payment-signing-links.create": _PAYMENTS,
    "supplier-payment-batches.create": _PAYMENTS,
    "supplier-payment-batches.cancel": _PAYMENTS,
    "supplier-payment-batches.preview": _PAYMENTS_READ,
    "supplier-payment-batches.file": _PAYMENTS_READ,
    "supplier-invoices.mark-bank-entered": _PAYMENTS,
    "supplier-payees.confirm": _PAYMENTS_RECORD,
    # The attest policy is an owner's or admin's (requireAdmin on its route).
    "supplier-invoices.attest-policy.update": _SETTINGS,
    # Bolaget records any writer keeps (companies:write would make them
    # owner/admin): meetings and decisions, capital decisions, the owners'
    # K10 inputs, owner loans, agreements, securities and group links. Any
    # writer, decided 2026-10-29. The ownership and signatory registers stay
    # on the scope default (SETTINGS) and refuse a member in run().
    "corporate-meetings.create": _BOOK_RECORD,
    "corporate-meetings.update": _BOOK_RECORD,
    "corporate-meetings.decisions.record": _BOOK_RECORD,
    "corporate-meetings.hold": _BOOK_RECORD,
    "dividends.create": _BOOK_RECORD,
    "capital-changes.create": _BOOK_RECORD,
    "k10-inputs.set": _BOOK_RECORD,
    "owner-loans.create": _BOOK_RECORD,
    "owner-loans.update": _BOOK_RECORD,
    "owner-loans.set-interest": _BOOK_RECORD,
    "agreements.create": _BOOK_RECORD,
    "agreements.update": _BOOK_RECORD,
    "agreements.end": _BOOK_RECORD,
    "securities.create": _BOOK_RECORD,
    "securities.update": _BOOK_RECORD,
    "group-links.create": _BOOK_RECORD,
    "group-links.update": _BOOK_RECORD,
    # Bank rows in and out of the feed, and links between documents: no books change.
    "bank-feed.start": _BOOK_HOUSE,
    "bank-feed.select": _BOOK_HOUSE,
    "bank-feed.restart": _BOOK_HOUSE,
    "bank-feed.sync": _BOOK_HOUSE,
    "bank-feed.disconnect": _BOOK_HOUSE,
    "bank-feed.invite": _BOOK_HOUSE,
    "pos-sales.fetch": _BOOK_HOUSE,
    "skattekonto.sync": _BOOK_HOUSE,
    "transactions.refresh-exchange-rate": _BOOK_HOUSE,
    "transactions.attach-document": _BOOK_HOUSE,
    "transactions.detach-document": _BOOK_HOUSE,
  }
)


def _stages(op: OperationLike) -> bool:
  return op.kind == "write" and op.mcp is not None and op.mcp.stage is not None


def operation_door(op: OperationLike) -> DoorClass | None:
  """An operation's door: its entry in OPERATION_DOORS, else its scope's default. Its staging comes from its MCP
  binding."""
  found = OPERATION_DOORS.get(op.id) or scope_door_spec(op.scope, op.kind == "read")
  if not found:
    return None
  return _with_staging(found, _stages(op))


# -- Hand-written v1 endpoints (with_api_v1, no operation behind them) -------------------------------------------------


class V1EndpointLike(Protocol):
  """The fields of a v1 endpoint the door reads; the v1 registry's endpoint definitions satisfy it."""

  @property
  def method(self) -> str: ...

  @property
  def path(self) -> str: ...

  @property
  def scope(self) -> str | None: ...

  @property
  def stage_supported(self) -> bool | None: ...


# Hand-written v1 endpoints whose scope's default is too coarse, or that no company permission governs.
V1_DOORS: Mapping[str, DoorSpec | OutsideDoor] = MappingProxyType(
  {
    "GET /api/v1/api-key": OUTSIDE["personal"],
    "GET /api/v1/health": OUTSIDE["public"],
    "POST /api/v1/companies": OUTSIDE["new_company"],
    "POST /api/v1/companies/:companyId/pending-operations/:id/approve": OUTSIDE["approval"],
    "POST /api/v1/companies/:companyId/pending-operations/:id/reject": OUTSIDE["approval"],
    # Settles a staged operation too, decided per operation: by who staged it.
    "POST /api/v1/companies/:companyId/pending-operations/:id/withdraw": OUTSIDE["approval"],
    "POST /api/v1/companies/:companyId/assets": _BOOK_RECORD,
    "PATCH /api/v1/companies/:companyId/assets/:id": _BOOK_RECORD,
    "DELETE /api/v1/companies/:companyId/assets/:id": _BOOK_RECORD,
    "POST /api/v1/companies/:companyId/dimensions/:id/values": _BOOK_RECORD,
    "PATCH /api/v1/companies/:companyId/dimensions/:id/values/:valueId": _BOOK_RECORD,
    "DELETE /api/v1/companies/:companyId/dimensions/:id/values/:valueId": _BOOK_RECORD,
    "POST /api/v1/companies/:companyId/reports/vat-declaration/filings": _TAX,
    "DELETE /api/v1/companies/:companyId/reports/vat-declaration/filings": _TAX,
    "POST /api/v1/companies/:companyId/fiscal-periods/:id/close": _PERIODS,
    "POST /api/v1/companies/:companyId/fiscal-periods/:id/lock": _PERIODS,
    "POST /api/v1/companies/:companyId/fiscal-periods/:id/year-end": _PERIODS,
    "POST /api/v1/companies/:companyId/imports/sie/upload": _BOOK_HOUSE,
    "POST /api/v1/companies/:companyId/employees": _PAYROLL_RECORD,
    "PATCH /api/v1/companies/:companyId/employees/:id": _PAYROLL_RECORD,
    "PUT /api/v1/companies/:companyId/employees/:id/absence": _PAYROLL_RECORD,
    "DELETE /api/v1/companies/:companyId/employees/:id/absence": _PAYROLL_RECORD,
    "PUT /api/v1/companies/:companyId/employees/:id/opening-balances": _PAYROLL_RECORD,
    "PUT /api/v1/companies/:companyId/employees/opening-balances": _PAYROLL_RECORD,
    "POST /api/v1/companies/:companyId/salary/premium-rules": _PAYROLL_RECORD,
    "PATCH /api/v1/companies/:companyId/salary/premium-rules/:id": _PAYROLL_RECORD,
    "DELETE /api/v1/companies/:companyId/salary/premium-rules/:id": _PAYROLL_RECORD,
    "PATCH /api/v1/companies/:companyId/salary/settings": _SETTINGS,
    "POST /api/v1/companies/:companyId/salary-runs/:id/payment-file": _PAYMENTS,
    "POST /api/v1/companies/:companyId/reconciliation/bank/run": _BOOK_RECORD,
    "DELETE /api/v1/companies/:companyId/suppliers/:id": _BOOK_RECORD,
    "POST /api/v1/companies/:companyId/suppliers/bulk-create": _BOOK_RECORD,
    "POST /api/v1/companies/:companyId/bank-connections/:connectionId/sync": _BOOK_HOUSE,
  }
)


def v1_endpoint_door(endpoint: V1EndpointLike, op: OperationLike | None = None) -> DoorRule | None:
  """A v1 endpoint's door. An operation's endpoint is the operation's door (pass it); a hand-written one is its V1_DOORS
  entry, else its scope's default (a GET reads). None: unclassified."""
  if op is not None:
    return operation_door(op)
  found: DoorSpec | OutsideDoor | None = V1_DOORS.get(f"{endpoint.method} {endpoint.path}")
  if found is None:
    found = scope_door_spec(endpoint.scope, endpoint.method == "GET") if endpoint.scope is not None and is_api_key_scope(endpoint.scope) else None
  if not found:
    return None
  if isinstance(found, OutsideDoor):
    return found
  return _with_staging(found, endpoint.stage_supported is True)


# -- Pending operation types, for the approval seam --------------------------------------------------------------------

# The pending types no operation stages (hand-written MCP tools, the daily batches, grants): the permission an approver
# needs. The MCP integration's test checks each tool's permission is the permission of the types it stages.
PENDING_TYPE_DOORS: Mapping[str, DoorSpec] = MappingProxyType(
  {
    "create_customer": _INVOICING_RECORD,
    "update_customer": _INVOICING_RECORD,
    "create_article": _INVOICING_RECORD,
    "update_article": _INVOICING_RECORD,
    "create_sales_order": _INVOICING_RECORD,
    "transition_sales_order": _INVOICING_RECORD,
    "register_sales_order_delivery": _INVOICING_RECORD,
    "create_invoice": _INVOICING,
    "update_invoice": _INVOICING,
    "create_invoice_from_sales_order": _INVOICING,
    "create_recurring_schedule": _INVOICING,
    "update_recurring_schedule": _INVOICING,
    "convert_invoice": _INVOICING,
    "credit_invoice": _INVOICING,
    "delete_draft_invoice": _INVOICING,
    "send_invoice": _INVOICING,
    "mark_invoice_paid": _INVOICING,
    "mark_invoice_sent": _INVOICING,
    "link_invoice_voucher": _INVOICING,
    "link_rot_rut_payout_voucher": _INVOICING,
    # The daily collections and reminder batches: an administrator approves
    # them in the web UI only (WEB_ONLY_APPROVAL_TYPES), as automatic mode is
    # an administrator's to switch on.
    "collections_daily_batch": _SETTINGS_LEDGER,
    "reminder_daily_batch": _SETTINGS_LEDGER,
    "create_dimension_value": _BOOK_RECORD,
    "create_supplier": _BOOK_RECORD,
    "create_asset": _BOOK_RECORD,
    "update_asset": _BOOK_RECORD,
    "delete_asset": _BOOK_RECORD,
    "dispose_asset": _BOOK,
    "arkiv_propose_fact": _BOOK_HOUSE,
    "link_document_to_voucher": _BOOK_HOUSE,
    "link_documents_to_vouchers": _BOOK_HOUSE,
    "create_transaction": _BOOK,
    "categorize_transaction": _BOOK,
    "uncategorize_transaction": _BOOK,
    "ignore_transaction": _BOOK,
    "match_transaction_invoice": _BOOK,
    "settle_rot_rut_payout": _BOOK,
    "bulk_book_inbox_items": _BOOK,
    "book_skattekonto_row": _BOOK,
    "book_skattekonto_rows": _BOOK,
    "book_mileage_period": _BOOK,
    "retag_line_dimensions": _BOOK,
    "link_supplier_invoice_voucher": _BOOK,
    "approve_supplier_invoice": _BOOK,
    "credit_supplier_invoice": _BOOK,
    "create_supplier_invoice_from_inbox": _BOOK,
    "create_voucher": _BOOK,
    "correct_entry": _BOOK,
    "reverse_entry": _BOOK,
    "set_opening_balances": _BOOK,
    "run_currency_revaluation": _BOOK,
    "post_annual_depreciation": _BOOK,
    "import_sie": _BOOK,
    "explain_voucher_gap": _BOOK,
    "reconciliation_match": _BOOK_RECORD,
    "reconciliation_unmatch": _BOOK_RECORD,
    "reconciliation_signoff": _BOOK_RECORD,
    "reconciliation_residual": _BOOK,
    "close_period": _PERIODS,
    "lock_period": _PERIODS,
    "run_year_end": _PERIODS,
    "post_kontantmetod_cutoff": _PERIODS,
    "create_salary_run": _PAYROLL,
    "update_salary_run": _PAYROLL,
    "set_run_salary": _PAYROLL,
    "update_payslip_line": _PAYROLL,
    "book_salary_run": _PAYROLL,
    "generate_agi": _PAYROLL,
    "vacation_year_close": _PAYROLL,
    "create_employee": _PAYROLL_RECORD,
    "update_employee": _PAYROLL_RECORD,
    "set_employee_opening_balances": _PAYROLL_RECORD,
    "register_absence": _PAYROLL_RECORD,
    "delete_absence": _PAYROLL_RECORD,
    "log_mileage_trip": _PAYROLL_RECORD,
    "submit_vat_declaration": _TAX,
    "submit_agi": _TAX,
    # Who may do what: decided by a person, never by an agent.
    "revoke_service_account": _MEMBERS,
    "create_grant": _AUTONOMY,
    "revoke_grant": _AUTONOMY,
  }
)

# Pending types an operation stages whose approver needs another permission than the staging door: anyone who writes
# may ask for a package to be switched, an owner or admin decides (the commit's own check).
PENDING_APPROVAL_DOORS: Mapping[str, DoorSpec] = MappingProxyType(
  {
    "enable_package": _SETTINGS,
    "disable_package": _SETTINGS,
  }
)


def pending_type_door(pending_type: str, op: OperationLike | None = None) -> DoorClass | None:
  """The door approving a pending operation of this type goes through: what the approver needs. Pass the operation
  that stages the type, if any (operation_for_pending_type). None: unclassified."""
  found: DoorSpec | DoorClass | None = PENDING_APPROVAL_DOORS.get(pending_type)
  if found is None:
    found = operation_door(op) if op is not None else PENDING_TYPE_DOORS.get(pending_type)
  if not found:
    return None
  return DoorClass(found.permission, found.effect, True, found.or_permission)


# -- Dashboard (session) routes ----------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _StagingSpec:
  """A session route that stages for a person to approve rather than commit (a member asking for a package switch)."""

  spec: DoorSpec


def _staging(door: DoorSpec) -> _StagingSpec:
  return _StagingSpec(door)


# Session write routes by path prefix, optionally with a method: the rule with the most path segments wins, a literal
# segment beats a `:param` one, and a rule naming the method beats one that does not. Keys are a path ('/api/invoices',
# every write method under it) or 'METHOD /api/...'. Extension routes by their public path. Every route of
# SESSION_ROUTE_PARITY but the machine endpoints resolves to one rule, and every rule wins for at least one route (the
# guard test). The order is the TS's: of two rules that score the same, the first wins.
SESSION_DOOR_RULES: Mapping[str, DoorSpec | _StagingSpec | OutsideDoor] = MappingProxyType(
  {
    # -- The person's own account, the byrå's team, links, staff --------
    "/api/account": OUTSIDE["personal"],
    "/api/auth": OUTSIDE["personal"],
    "/api/user": OUTSIDE["personal"],
    "/api/legal": OUTSIDE["personal"],
    "/api/notices": OUTSIDE["personal"],
    "/api/kpi": OUTSIDE["personal"],
    "/api/support": OUTSIDE["personal"],
    "/api/sandbox": OUTSIDE["personal"],
    "/api/onboarding/books": OUTSIDE["personal"],
    "/api/agents/community": OUTSIDE["personal"],
    "PATCH /api/agent/conversations/:id": OUTSIDE["personal"],
    # The member's own BankID signing, as the signer named.
    "/api/signing": OUTSIDE["personal"],
    # The person's own switch for the attest mail.
    "PUT /api/supplier-invoices/attest-policy/mail": OUTSIDE["personal"],
    "/api/byra": OUTSIDE["team"],
    "/api/clients": OUTSIDE["team"],
    "/api/team": OUTSIDE["team"],
    "/api/attest": OUTSIDE["link"],
    "/api/betala": OUTSIDE["link"],
    "/api/koppla": OUTSIDE["link"],
    "/api/signera": OUTSIDE["link"],
    # Anyone checks a signed file by its hash; it changes nothing.
    "POST /api/verifiera": OUTSIDE["public"],
    "/api/community": OUTSIDE["platform"],
    "POST /api/company/check-org-number": OUTSIDE["new_company"],
    # Starting an aktiebolag (lib/formation): the founder's own draft before
    # the company exists, and the setup that creates it.
    "/api/formation": OUTSIDE["new_company"],
    "POST /api/pending-operations/:id/commit": OUTSIDE["approval"],
    "POST /api/pending-operations/:id/reject": OUTSIDE["approval"],
    "POST /api/pending-operations/bulk-commit": OUTSIDE["approval"],
    "POST /api/pending-operations/bulk-reject": OUTSIDE["approval"],
    "POST /api/agent/conversations/:id/reject-pending": OUTSIDE["approval"],
    # -- The assistant and the agents' own surfaces --------------------
    "/api/agent": _BOOK_HOUSE,
    # The question list (lib/questions): answering, closing and reopening a question, as the saved facts beside it.
    "/api/questions": _BOOK_HOUSE,
    "POST /api/agent/ask": _READER_HOUSE,
    "POST /api/agent/invoke": _READER_HOUSE,
    "POST /api/agent/categorize": _READ,
    "/api/agents/knowledge": _BOOK_HOUSE,
    "/api/skills": _BOOK_HOUSE,
    "/api/grants": _BOOK_HOUSE,
    # A member's revocation stages; an owner or admin approves it (revoke_grant).
    "POST /api/grants/:id/revoke": _staging(_BOOK_RECORD),
    # The company's kill switch for its rules for automatic booking.
    "POST /api/grants/pause": _AUTONOMY,
    "POST /api/mcp-oauth/authorize": _CONNECT,
    # Minting a manual key: owner or admin, as today.
    "POST /api/settings/api-keys": _MEMBERS,
    # One's own key; a colleague's needs an owner or admin (the handler checks).
    "/api/settings/api-keys/:id": _CONNECT,
    # The person's own redirect URIs for a self-hosted app's OAuth flow.
    "/api/settings/oauth-clients": OUTSIDE["personal"],
    # -- The company, its members and settings --------------------------
    # The person's own active company (user_preferences); the route checks
    # the membership and the seat gate of the company switched to.
    "POST /api/company/switch": OUTSIDE["personal"],
    "/api/company/:id/delete": _SETTINGS,
    "/api/company/:id/migration-reset": _SETTINGS,
    "PATCH /api/company/current": _SETTINGS,
    # The 18.7 model choice (K3 18.3A): requireAdmin today.
    "PATCH /api/company/accounting-policies": _SETTINGS,
    "/api/company/members": _MEMBERS,
    "PATCH /api/onboarding/state": _SETTINGS,
    "PUT /api/settings": _SETTINGS,
    "/api/settings/registered-office": _SETTINGS,
    "/api/settings/collections": _SETTINGS,
    "/api/settings/data-sharing": _SETTINGS,
    "/api/settings/skattekonto-account": _SETTINGS,
    "POST /api/settings/skattekonto-account/transfer-draft": _PAYMENTS,
    "/api/settings/booking-templates": _BOOK_RECORD,
    "/api/settings/counterparty-templates": _BOOK_RECORD,
    "/api/settings/peppol": _BOOK_RECORD,
    "/api/settings/logo": _SETTINGS,
    "/api/settings/invoice-font": _SETTINGS,
    # A member asks for a package switch; an owner or admin approves it (enable_package).
    "/api/packages": _staging(_BOOK_RECORD),
    "/api/billing": _READER_HOUSE,
    # Bank payment packs charge the company's card: a company decision, and
    # the owner's alone (the handler checks the role).
    "POST /api/billing/payment-packs": _SETTINGS,
    # Asking for more of a priced service than the month includes: any member
    # who records may ask; the operators open the charge by hand.
    "POST /api/billing/usage/requests": _BOOK_RECORD,
    "/api/calendar": _BOOK_HOUSE,
    "/api/deadlines": _BOOK_HOUSE,
    "/api/tax-deadlines": _BOOK_HOUSE,
    "/api/rules": _BOOK_RECORD,
    # Hard blocks (accounted#130): which bookings no key, rule for automatic
    # booking, bulk path or one click may post. Owner or admin, like the
    # grants' kill switch; every member reads them.
    "POST /api/rules/blocks": _AUTONOMY,
    "DELETE /api/rules/blocks/:ruleId": _AUTONOMY,
    "PATCH /api/pending-operations/:id/items": _SETTINGS_LEDGER,
    # -- Bookkeeping ----------------------------------------------------
    "/api/bookkeeping": _BOOK,
    "/api/bookkeeping/accounts": _BOOK_RECORD,
    "POST /api/bookkeeping/proposal-preview": _READ,
    # Computes the transition vouchers and writes nothing; commit is BOOK.
    "POST /api/bookkeeping/k3-transition/preview": _READ,
    "/api/bookkeeping/fiscal-periods": _PERIODS,
    "POST /api/bookkeeping/fiscal-periods/:id/accruals": _BOOK,
    "/api/bookkeeping/fiscal-periods/:id/depreciation": _BOOK,
    "POST /api/bookkeeping/fiscal-periods/:id/opening-balance-review": _BOOK,
    # The IB review's SIE file: requireAdmin today.
    "POST /api/bookkeeping/fiscal-periods/:id/opening-balance-review/sie-file": _SETTINGS_LEDGER,
    "/api/dimensions": _BOOK_RECORD,
    # Budgets (accounted#134): planning data, a register write like
    # budgets.* (OPERATION_DOORS); the import's preview only reads.
    "/api/budgets": _BOOK_RECORD,
    "POST /api/budgets/:id/import/preview": _READ,
    "POST /api/dimensions/tagging/apply": _BOOK,
    "/api/cash-accounts": _BOOK_RECORD,
    # invoice_payee_defaults: its RLS write policy is owner and admin.
    "PUT /api/cash-accounts/payee-defaults": _SETTINGS,
    "/api/transactions": _BOOK,
    "POST /api/transactions/suggest-categories": _READ,
    "/api/transactions/:id/attach-document": _BOOK_HOUSE,
    "POST /api/transactions/:id/refresh-exchange-rate": _BOOK_HOUSE,
    "/api/reconciliation": _BOOK_RECORD,
    "POST /api/reconciliation/accounts/:accountKey/residual": _BOOK,
    "/api/reconciliation/accounts/:accountKey/attachments": _BOOK_HOUSE,
    "POST /api/reconciliation/bank/mark-opening-balance": _BOOK,
    "/api/documents": _BOOK_HOUSE,
    "/api/arkiv": _BOOK_HOUSE,
    "POST /api/arkiv/facts/:id/revert": _BOOK_RECORD,
    "/api/signing-requests": _BOOK_HOUSE,
    "/api/receipt-hunt": _BOOK_HOUSE,
    "/api/inkorg": _BOOK,
    "/api/inkorg/portals": _BOOK_HOUSE,
    "/api/parties": _BOOK_RECORD,
    "POST /api/parties/:id/setoffs": _INVOICING,
    "/api/extensions/:sector/:slug/data": _BOOK_HOUSE,
    "/api/import": _BOOK,
    "POST /api/import/bank-file/parse": _READ,
    "POST /api/import/bank-file/check-duplicates": _READ,
    # A viewer imports a bank file too: its rows land uncategorised (rawInsertOnly).
    "POST /api/import/bank-file/execute": _READER_HOUSE,
    "POST /api/import/skattekonto-file/parse": _READ,
    "POST /api/import/opening-balance/parse": _READ,
    "POST /api/import/sie/parse": _READ,
    # The append preview (issue #108): reads the file and the books, writes nothing.
    "POST /api/import/sie/append-plan": _READ,
    "POST /api/import/sie/upload": _BOOK_HOUSE,
    "POST /api/import/documents/preview": _READ,
    "POST /api/import/documents/attach": _BOOK_HOUSE,
    "POST /api/import/customers/parse": _READ,
    "POST /api/import/suppliers/parse": _READ,
    "POST /api/import/articles/parse": _READ,
    "POST /api/import/articles/match": _READ,
    "POST /api/import/customers/execute": _INVOICING_RECORD,
    "POST /api/import/articles/execute": _INVOICING_RECORD,
    "POST /api/import/suppliers/execute": _BOOK_RECORD,
    "/api/import/registers": _BOOK_RECORD,
    "/api/bank": _BOOK_HOUSE,
    "PATCH /api/bank/connections/:id/ledgers": _BOOK_RECORD,
    # Inviting the firmatecknare to connect a bank: requireAdmin today.
    "POST /api/bank/open-payments/invites": _SETTINGS,
    "/api/digital-mailboxes": _SETTINGS,
    "POST /api/digital-mailboxes/:provider/sync": _BOOK_HOUSE,
    "/api/assets": _BOOK_RECORD,
    "POST /api/assets/:id/dispose": _BOOK,
    # Agreements, ställda säkerheter, eventualförpliktelser and group links:
    # registers, nothing posts to the ledger (requireWrite today).
    "/api/commitments": _BOOK_RECORD,
    "/api/expense-claims": _BOOK,
    "POST /api/expense-claims/suggest-template": _READ,
    "/api/pos-sales": _BOOK_RECORD,
    "POST /api/pos-sales/fetch": _BOOK_HOUSE,
    "POST /api/pos-sales/days/:id/book": _BOOK,
    "/api/webshop-orders": _BOOK,
    "POST /api/webshop-orders/:id/create-invoice": _INVOICING,
    # Reads a Kustom settlement file onto the Orders page; books nothing.
    "POST /api/webshop-orders/kustom-settlement": _BOOK_HOUSE,
    "PUT /api/webshop-orders/settings": _BOOK_RECORD,
    # -- Bolaget: the company's statutory registers ---------------------
    # Ownership and signatories: the aktiebok, the share classes, the roles,
    # the firmateckning, the verkliga huvudmän, the register's people
    # (identity and address of holders and role persons) and the register
    # settings (avstämningsbolag). Owner/admin (requireAdmin).
    "/api/bolaget/share-register": _SETTINGS,
    "/api/bolaget/share-classes": _SETTINGS,
    "/api/bolaget/roles": _SETTINGS,
    "/api/bolaget/signatory-rules": _SETTINGS,
    "/api/bolaget/beneficial-owners": _SETTINGS,
    "/api/bolaget/people": _SETTINGS,
    "/api/bolaget/settings": _SETTINGS,
    # Meetings and minutes: an adopted election changes the roles when the
    # minutes are signed; nothing posts to the ledger. Any writer.
    "/api/bolaget/meetings": _BOOK_RECORD,
    # Capital events: recording a decision, cancelling it, the KU31 answer
    # and linking a payout already booked write the register; booking a
    # decision, paying a dividend and a shareholder contribution post
    # through the engine.
    "/api/bolaget/capital": _BOOK_RECORD,
    "POST /api/bolaget/capital/dividends/:id/book": _BOOK,
    "POST /api/bolaget/capital/dividends/:id/pay": _BOOK,
    "POST /api/bolaget/capital/contributions": _BOOK,
    "POST /api/bolaget/capital/changes/:id/book": _BOOK,
    # Owner tax: the K10 inputs and the owner loan register; nothing posts.
    "/api/bolaget/owner-tax": _BOOK_RECORD,
    # -- Invoicing ------------------------------------------------------
    "/api/invoices": _INVOICING,
    "POST /api/invoices/preview-pdf": _INVOICING_READ,
    "POST /api/invoices/preview-email": _INVOICING_READ,
    "POST /api/invoices/:id/quote-status": _INVOICING_RECORD,
    "PUT /api/invoices/autogiro/settings": _INVOICING_RECORD,
    "/api/customers": _INVOICING_RECORD,
    "/api/articles": _INVOICING_RECORD,
    "/api/sales-orders": _INVOICING_RECORD,
    "POST /api/sales-orders/:id/create-invoice": _INVOICING,
    "/api/reminders": _INVOICING,
    # Automatic reminders: requireAdmin today.
    "POST /api/reminders/automatic": _SETTINGS_LEDGER,
    "/api/collections": _BOOK,
    "/api/rot-rut": _INVOICING,
    "POST /api/rot-rut/payout-requests/:id/settle": _BOOK,
    "POST /api/vat/validate": _INVOICING_READ,
    # -- Suppliers and payments -----------------------------------------
    "/api/suppliers": _BOOK_RECORD,
    "/api/supplier-invoices": _BOOK,
    "/api/supplier-invoices/payment-batches": _PAYMENTS,
    "POST /api/supplier-invoices/payment-batches/preview": _PAYMENTS_READ,
    "POST /api/supplier-invoices/:id/payee": _PAYMENTS_RECORD,
    "POST /api/supplier-invoices/:id/bank-entered": _PAYMENTS,
    "PUT /api/supplier-invoices/attest-policy": _SETTINGS,
    "/api/payments": _PAYMENTS,
    # -- Payroll --------------------------------------------------------
    "/api/salary": _PAYROLL,
    "/api/salary/employees": _PAYROLL_RECORD,
    "/api/salary/premium-rules": _PAYROLL_RECORD,
    "/api/salary/runs/:id/payment": _PAYMENTS,
    # The vacation liability method: requireAdmin today.
    "POST /api/salary/vacation-liability/method": _SETTINGS,
    "/api/mileage": _PAYROLL_RECORD,
    "POST /api/mileage/book": _BOOK,
    "POST /api/mileage/salary-push": _PAYROLL,
    # -- Moms, declarations and Skatteverket ----------------------------
    "/api/reports": _TAX,
    # A person's liquidity forecast rows: planning data no verifikat reads,
    # the same door as forecast:write on v1 and MCP.
    "/api/reports/cash-forecast/rows": _BOOK_HOUSE,
    "/api/tax-assessment-notices": _TAX,
    "/api/skatteverket": _TAX,
    # -- Extension routes, through the dispatcher -----------------------
    "/api/extensions/ext/arcim-migration": _BOOK,
    "/api/extensions/ext/cloud-backup": _BOOK_HOUSE,
    # The company's own sending domain: owner or admin (the handler checks).
    "/api/extensions/ext/email": _SETTINGS,
    "/api/extensions/ext/enable-banking": _BOOK_HOUSE,
    # A viewer syncs too: its rows land uncategorised (rawInsertOnly).
    "POST /api/extensions/ext/enable-banking/sync": _READER_HOUSE,
    "/api/extensions/ext/invoice-inbox": _BOOK_HOUSE,
    "POST /api/extensions/ext/invoice-inbox/items/:id/convert": _BOOK,
    "POST /api/extensions/ext/invoice-inbox/items/:id/book-direct": _BOOK,
    "POST /api/extensions/ext/invoice-inbox/items/bulk-book": _BOOK,
    "POST /api/extensions/ext/invoice-inbox/items/:id/suggest-booking": _READ,
    # The company's inbox address: owner or admin (the handler checks).
    "/api/extensions/ext/invoice-inbox/inbox": _SETTINGS,
    "/api/extensions/ext/mail": _BOOK_HOUSE,
    # Disconnecting only reduces access: the person who connected the
    # mailbox may always do it, a colleague's needs an owner or admin.
    "DELETE /api/extensions/ext/mail/connections": _READER_HOUSE,
    "/api/extensions/ext/shopify": _BOOK_HOUSE,
    "/api/extensions/ext/stripe": _BOOK_HOUSE,
    "/api/extensions/ext/woocommerce": _BOOK_HOUSE,
    "/api/extensions/ext/zettle": _BOOK_HOUSE,
    "/api/extensions/ext/skatteverket": _TAX,
    # Validates against Skatteverket and files nothing (exempt from requireSkvWriteRole).
    "POST /api/extensions/ext/skatteverket/declaration/validate": _READ,
    # Deletes only the caller's own Skatteverket token.
    "POST /api/extensions/ext/skatteverket/disconnect": OUTSIDE["personal"],
    "/api/extensions/ext/skatteverket/skattekonto": _BOOK,
    "POST /api/extensions/ext/skatteverket/skattekonto/sync": _BOOK_HOUSE,
    "POST /api/extensions/ext/skatteverket/skattekonto/transaktioner/group-match-candidates": _READ,
    "POST /api/extensions/ext/skatteverket/skattekonto/transaktioner/:id/match": _BOOK_RECORD,
    "PATCH /api/extensions/ext/skatteverket/skattekonto/transaktioner/:id/ignore": _BOOK_RECORD,
    "POST /api/extensions/ext/tic/lookup": OUTSIDE["new_company"],
    "/api/extensions/ext/tic/bankid": OUTSIDE["personal"],
    "/api/extensions/ext/whatsapp-inbox": OUTSIDE["personal"],
  }
)


@dataclass(frozen=True, slots=True)
class _ParsedRule:
  key: str
  method: str | None
  segments: tuple[str, ...]
  rule: DoorSpec | _StagingSpec | OutsideDoor


def _parse(key: str, rule: DoorSpec | _StagingSpec | OutsideDoor) -> _ParsedRule:
  space = key.find(" ")
  method = None if space == -1 else key[:space]
  path = key if space == -1 else key[space + 1 :]
  return _ParsedRule(key, method, tuple(s for s in path.split("/") if s), rule)


_PARSED_RULES: tuple[_ParsedRule, ...] = tuple(_parse(key, rule) for key, rule in SESSION_DOOR_RULES.items())


def _is_param(segment: str) -> bool:
  return segment.startswith(":")


def _score(rule: _ParsedRule, method: str, path: list[str], mode: Literal["key", "request"]) -> int | None:
  """How well a rule matches a route: None when it does not, else a score (more segments, then more literal segments,
  then a named method). In `key` mode the path is a route key's pattern and a rule's `:param` matches only a `:param`;
  in `request` mode the path is concrete and a `:param` matches any segment."""
  if rule.method is not None and rule.method != method:
    return None
  if len(rule.segments) > len(path):
    return None
  literals = 0
  for want, have in zip(rule.segments, path, strict=False):
    if _is_param(want):
      if mode == "key" and not _is_param(have):
        return None
    else:
      if want != have:
        return None
      literals += 1
  return len(rule.segments) * 10_000 + literals * 10 + (1 if rule.method else 0)


def _best_rule(method: str, path: list[str], mode: Literal["key", "request"]) -> _ParsedRule | None:
  best: _ParsedRule | None = None
  best_score = -1
  for rule in _PARSED_RULES:
    s = _score(rule, method, path, mode)
    if s is not None and s > best_score:
      best = rule
      best_score = s
  return best


def _to_door(rule: DoorSpec | _StagingSpec | OutsideDoor) -> DoorRule:
  if isinstance(rule, OutsideDoor):
    return rule
  if isinstance(rule, _StagingSpec):
    return _with_staging(rule.spec, True)
  return _with_staging(rule, False)


def _segments(path: str) -> list[str]:
  return [s for s in path.split("/") if s]


def _split_route_key(route_key: str) -> tuple[str, str]:
  parts = route_key.split(" ")
  return parts[0], parts[1]


def session_rule_for_key(route_key: str) -> str | None:
  """The rule key that classifies a session route key ('POST /api/invoices/:id/send'), or None."""
  method, path = _split_route_key(route_key)
  rule = _best_rule(method, _segments(path), "key")
  return rule.key if rule else None


def session_route_door(route_key: str) -> DoorRule | None:
  """The door of a session route key ('POST /api/invoices/:id/send'). None: unclassified."""
  method, path = _split_route_key(route_key)
  rule = _best_rule(method, _segments(path), "key")
  return _to_door(rule.rule) if rule else None


def session_request_door(method: str, pathname: str) -> DoorRule | None:
  """The door of a concrete session request ('POST', '/api/invoices/<uuid>/send'). None: unclassified."""
  rule = _best_rule(method.upper(), _segments(pathname), "request")
  return _to_door(rule.rule) if rule else None
