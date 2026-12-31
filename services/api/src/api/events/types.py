"""Core event types (port of src/lib/events/types.ts): the 101 events of the in-process bus, one pydantic payload model
per event type (PLAN 4.5).

Field names are Python's; the wire names (what event_log stores and webhook receivers get) are the TS camelCase
aliases. `payload.to_wire()` is the TS object as JSON.stringify writes it: keys in declaration order, an optional key
left out unless the emitter set it, numbers as JSON numbers. Entity rows (JournalEntry, Invoice, ...) are the row
mappings the emitter holds, carried as plain dicts.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, ClassVar, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict
from pydantic.alias_generators import to_camel

from api.common.js_json import to_js_value

type Entity = dict[str, Any]
type Number = int | float | Decimal
"""A non-money number (a confidence, a duration, a cooldown). Money fields are Decimal, never float."""

type DocumentExtractionOwner = Literal["invoice-inbox", "none"]
"""Who runs AI extraction on an uploaded document: the invoice inbox (it extracts and mirrors itself), or nobody (the
caller already holds the booking). Unset: the document-extraction module extracts (default)."""


def _id_to_str(value: Any) -> Any:
  """Emit sites hold ids as UUIDs; the payload carries the string the TS carried."""
  return str(value) if isinstance(value, UUID) else value


IdStr = Annotated[str, BeforeValidator(_id_to_str)]

type McpActorType = Literal["user", "api_key", "mcp_oauth", "cron", "anonymous"]

type LockDateChangeVia = Literal["app", "api", "approval", "auto_lock"]
"""The door a lock date change came through: the settings page ('app'), a direct v1 API call ('api'), the approval of a
staged change, from MCP or ?stage=true ('approval'), or the automatic lock, the nightly job that acts on
company_settings.auto_lock_period_days ('auto_lock'). Nobody is behind an 'auto_lock' change."""

type McpClientSource = Literal["oauth", "client_info", "bridge", "user_agent", "none"]
"""Where an MCP event's `client` label came from when the request carried no client marker: the provider stored on an
OAuth key, the clientInfo name of a stateless request, the User-Agent of the stdio bridge (accounted-mcp, gnubok-mcp)
with the client name it carries, any other User-Agent, or nothing at all (label 'other'). Absent on rows labelled by the
marker."""

type QuestionCloseReason = Literal["dont_know", "not_relevant", "settled", "withdrawn"]
"""lib/questions/types.ts QUESTION_CLOSE_REASONS (the company_questions.close_reason CHECK values)."""


class EventPayload(BaseModel):
  model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, frozen=True, arbitrary_types_allowed=True)

  event_type: ClassVar[str]

  user_id: IdStr
  company_id: IdStr

  # Where the TS payload literal put the actor and tenant keys: after the event's own fields (or, for a few events,
  # before them or in another order).
  wire_head: ClassVar[tuple[str, ...]] = ()
  wire_tail: ClassVar[tuple[str, ...]] = ("userId", "companyId")

  def to_wire(self) -> dict[str, Any]:
    """The payload object as the TS emitter built it (camelCase keys, unset optionals absent, the event's own fields
    first and `userId`, `companyId` last, as types.ts declares them)."""
    dumped = self.model_dump(mode="python", by_alias=True, exclude_unset=True)
    placed = (*self.wire_head, *self.wire_tail)
    ordered = {k: dumped[k] for k in self.wire_head if k in dumped}
    ordered.update({k: v for k, v in dumped.items() if k not in placed})
    ordered.update({k: dumped[k] for k in self.wire_tail if k in dumped})
    return to_js_value(ordered)


EVENT_PAYLOADS: dict[str, type[EventPayload]] = {}


def _event(event_type: str) -> Any:
  def register(cls: type[EventPayload]) -> type[EventPayload]:
    cls.event_type = event_type
    EVENT_PAYLOADS[event_type] = cls
    return cls

  return register


@dataclass(frozen=True, slots=True)
class CoreEvent:
  """`{ type, payload }` of the TS CoreEvent union."""

  type: str
  payload: EventPayload


def event(payload: EventPayload) -> CoreEvent:
  return CoreEvent(type=payload.event_type, payload=payload)


# ── Bookkeeping ──────────────────────────────────────────────────────────────────────────────────────────────────


@_event("journal_entry.drafted")
class JournalEntryDrafted(EventPayload):
  entry: Entity


@_event("journal_entry.committed")
class JournalEntryCommitted(EventPayload):
  entry: Entity


@_event("journal_entry.corrected")
class JournalEntryCorrected(EventPayload):
  original: Entity
  storno: Entity
  corrected: Entity
  # An in-process instruction to the template consumer; minimise_payload drops it from every outbound surface.
  keep_learned_templates: Literal[True] | None = None


@_event("journal_entry.reversed")
class JournalEntryReversed(EventPayload):
  original_entry: Entity
  reversal_entry: Entity


@_event("journal_entry.cancelled")
class JournalEntryCancelled(EventPayload):
  entry: Entity


@_event("journal_entry.deleted")
class JournalEntryDeleted(EventPayload):
  entry_id: str
  voucher_series: str
  voucher_number: int


# ── Documents ────────────────────────────────────────────────────────────────────────────────────────────────────


class DocumentRef(BaseModel):
  model_config = ConfigDict(frozen=True)
  id: str
  file_name: str


@_event("document.uploaded")
class DocumentUploaded(EventPayload):
  document: Entity
  # Set by the invoice inbox on documents it extracts itself, so document extraction yields instead of racing it;
  # 'none' is an explicit opt-out (the uploader already knows the booking).
  extraction_owner: DocumentExtractionOwner | None = None


@_event("document.accessed")
class DocumentAccessed(EventPayload):
  document: DocumentRef


@_event("document.deleted")
class DocumentDeleted(EventPayload):
  document: DocumentRef


# BankID document signing (lib/signing). Payloads carry ids, positions and times only: never a name typed by the sender,
# an address or a personnummer. user_id is the person who sent the request.


@_event("signing.requested")
class SigningRequested(EventPayload):
  signing_request_id: str
  document_id: str
  signer_count: int
  created_via: Literal["app", "api", "mcp"]
  annual_report_version_id: str | None


@_event("signing.signer_signed")
class SigningSignerSigned(EventPayload):
  signing_request_id: str
  signer_id: str
  position: int
  signed_at: str


@_event("signing.declined")
class SigningDeclined(EventPayload):
  signing_request_id: str
  signer_id: str
  position: int


@_event("signing.completed")
class SigningCompleted(EventPayload):
  signing_request_id: str
  document_id: str
  signed_document_id: str | None
  evidence_document_id: str | None
  annual_report_version_id: str | None


@_event("signing.cancelled")
class SigningCancelled(EventPayload):
  signing_request_id: str


@_event("document.classified")
class DocumentClassified(EventPayload):
  """Arkiv said what a document is (a model or a person); the invoice inbox routes it on this."""

  document: DocumentRef
  doc_type: str
  admission: Literal["admitted", "held"]
  decided_by: Literal["model", "human"]


# ── Invoicing ────────────────────────────────────────────────────────────────────────────────────────────────────


@_event("invoice.created")
class InvoiceCreated(EventPayload):
  invoice: Entity


@_event("invoice.draft_deleted")
class InvoiceDraftDeleted(EventPayload):
  """Hard delete of an un-finalized, unnumbered draft; only the identifiers (the row is gone)."""

  invoice_id: str


@_event("invoice.sent")
class InvoiceSent(EventPayload):
  invoice: Entity


@_event("invoice.cancelled")
class InvoiceCancelled(EventPayload):
  """A quote or proforma makulerad; the row stays with status 'cancelled' and the event log is its audit trail."""

  invoice: Entity


@_event("invoice.paid")
class InvoicePaid(EventPayload):
  invoice: Entity
  payment_amount: Decimal
  payment_date: str


@_event("credit_note.created")
class CreditNoteCreated(EventPayload):
  credit_note: Entity


@_event("invoice.uncredited")
class InvoiceUncredited(EventPayload):
  """ "Ångra kreditering": the original back from 'credited', its credit note kept as cancelled. reversal_entry_id is
  null when the credit note's verifikat was already stornoed or never posted; delivery_basis is what the person relied
  on that the credit note never reached the customer."""

  invoice: Entity
  credit_note_id: str
  reversal_entry_id: str | None
  delivery_basis: Literal["no_delivery", "attested_not_delivered"]


@_event("recurring_invoice.executed")
class RecurringInvoiceExecuted(EventPayload):
  """Emitted by the daily cron after a schedule spawns an invoice; `auto_sent` says whether the email also went out."""

  schedule_id: str
  invoice: Entity
  auto_sent: bool
  warning: str | None


# ── Banking ──────────────────────────────────────────────────────────────────────────────────────────────────────


@_event("transaction.synced")
class TransactionSynced(EventPayload):
  transactions: list[Entity]


@_event("transaction.categorized")
class TransactionCategorized(EventPayload):
  transaction: Entity
  account: str
  tax_code: str


@_event("transaction.reconciled")
class TransactionReconciled(EventPayload):
  transaction: Entity
  journal_entry_id: str
  method: str


@_event("reconciliation.matched")
class ReconciliationMatched(EventPayload):
  account_key: str
  external_id: str
  journal_entry_id: str
  method: Literal["manual", "proposal"]


@_event("reconciliation.unmatched")
class ReconciliationUnmatched(EventPayload):
  account_key: str
  external_id: str
  previous_journal_entry_id: str | None


@_event("reconciliation.signed_off")
class ReconciliationSignedOff(EventPayload):
  account_key: str
  signoff_id: str
  through_date: str
  unexplained_difference: Decimal | None


@_event("reconciliation.reopened")
class ReconciliationReopened(EventPayload):
  account_key: str
  signoff_id: str
  through_date: str
  reason: str | None


@_event("bank_connection.consent_granted")
class BankConnectionConsentGranted(EventPayload):
  connection_id: str
  bank_name: str | None
  account_count: int
  consent_expires_at: str | None


@_event("bank_connection.account_selection_changed")
class BankConnectionAccountSelectionChanged(EventPayload):
  connection_id: str
  bank_name: str | None
  previous_status: str
  new_status: str
  enabled_count: int
  total_count: int
  # Set by a ledger-account change (lib/cash-accounts/ledger-change.ts): which bank account moved from which 19xx
  # account to which, kept in event_log as the behandlingshistorik of the change. Items keep their TS keys
  # (cashAccountId, uid, from, to).
  ledger_changes: list[Entity] | None = None


@_event("bank_connection.revoked")
class BankConnectionRevoked(EventPayload):
  connection_id: str
  bank_name: str | None


@_event("bank_connection.superseded")
class BankConnectionSuperseded(EventPayload):
  """connection_id is the SUPERSEDED (old) row, mirroring .revoked."""

  connection_id: str
  superseded_by_id: str
  bank_name: str | None


@_event("bank_connection.consent_denied")
class BankConnectionConsentDenied(EventPayload):
  connection_id: str
  bank_name: str | None
  psu_type: str | None
  error_code: str
  error_description: str | None
  prior_status: str


@_event("bank_connection.finalize_failed")
class BankConnectionFinalizeFailed(EventPayload):
  connection_id: str
  bank_name: str | None
  reason: str
  prior_status: str


@_event("bank_connection.sync_failed")
class BankConnectionSyncFailed(EventPayload):
  connection_id: str
  bank_name: str | None
  provider: Literal["enable_banking", "accounted_connect", "open_payments"]
  trigger: Literal["agent", "cron", "manual"]
  error_class: Literal["session_expired", "consent_refused", "bank_unavailable", "rate_limited", "throttled", "connector", "unknown"]
  """throttled: the bank's short throttle (Open Payments), a retry in a minute; rate_limited: the daily cap;
  consent_refused: a permanent consent failure code (Open Payments), the row needs a renewal like session_expired."""
  status: str
  diagnostic: str
  """Redacted summary (class name + scrubbed phrase); never a raw provider body."""
  http_status: int | None = None
  eb_code: str | None = None
  cooldown_seconds: Number | None = None
  bank_retry_after_seconds: Number | None = None


# ── Integrations lifecycle ───────────────────────────────────────────────────────────────────────────────────────


@_event("stripe.connected")
class StripeConnected(EventPayload):
  connection_id: str
  stripe_account_id: str
  livemode: bool


@_event("stripe.disconnected")
class StripeDisconnected(EventPayload):
  connection_id: str
  stripe_account_id: str | None
  reason: Literal["user", "revoked_upstream"]


@_event("woocommerce.connected")
class WoocommerceConnected(EventPayload):
  connection_id: str
  store_url: str


@_event("woocommerce.disconnected")
class WoocommerceDisconnected(EventPayload):
  connection_id: str
  store_url: str | None
  reason: Literal["user", "revoked_upstream"]


@_event("shopify.connected")
class ShopifyConnected(EventPayload):
  connection_id: str
  shop_domain: str


@_event("shopify.disconnected")
class ShopifyDisconnected(EventPayload):
  connection_id: str
  shop_domain: str | None
  reason: Literal["user", "revoked_upstream"]


@_event("zettle.connected")
class ZettleConnected(EventPayload):
  connection_id: str
  organization_uuid: str


@_event("zettle.disconnected")
class ZettleDisconnected(EventPayload):
  connection_id: str
  organization_uuid: str | None
  reason: Literal["user", "revoked_upstream"]


@_event("pos.connected")
class PosConnected(EventPayload):
  """A point-of-sale venue connected through Accounted Connect. Internal: not persisted to event_log and not a public
  webhook; the suggestion detectors listen to it."""

  connection_id: str
  provider: str


# ── Periods, parties, articles ───────────────────────────────────────────────────────────────────────────────────


@_event("period.locked")
class PeriodLocked(EventPayload):
  period: Entity


@_event("period.unlocked")
class PeriodUnlocked(EventPayload):
  period: Entity


@_event("period.year_closed")
class PeriodYearClosed(EventPayload):
  period: Entity


@_event("period.lock_date_changed")
class PeriodLockDateChanged(EventPayload):
  """The company-wide lock date (company_settings.bookkeeping_locked_through) was set, moved or removed. lock_date is
  None when the lock was removed, which is a move backward. `via` names the door, never the person. Via 'auto_lock'
  nobody is behind it: user_id is then the company's creator, only because event_log files every row under a user."""

  previous_lock_date: str | None
  lock_date: str | None
  direction: Literal["forward", "backward"]
  via: LockDateChangeVia
  reopened_filed_vat_periods: list[Entity]
  """lib/vat/filed-periods-reopened.ts ReopenedVatPeriod items: tax_period, period_start, period_end, filed_on."""


@_event("customer.created")
class CustomerCreated(EventPayload):
  customer: Entity


@_event("article.created")
class ArticleCreated(EventPayload):
  article: Entity


@_event("article.updated")
class ArticleUpdated(EventPayload):
  article: Entity


@_event("article.deleted")
class ArticleDeleted(EventPayload):
  article_id: str


@_event("supplier.created")
class SupplierCreated(EventPayload):
  supplier: Entity


# ── Dimension values ─────────────────────────────────────────────────────────────────────────────────────────────


class DimensionValueSnapshot(BaseModel):
  """A dimension value as its events carry it: the v1 resource (GET /dimensions, values[]) plus the dimension's SIE
  number and name, so a receiver knows a projekt (6) from a kostnadsställe (1) without a lookup. is_active false means
  archived."""

  model_config = ConfigDict(frozen=True)
  id: IdStr
  dimension_id: IdStr
  sie_dim_no: int
  dimension_name: str
  code: str
  name: str
  is_active: bool
  start_date: str | None
  end_date: str | None


class DimensionValueEventPayload(EventPayload):
  """One event per kind of change, whichever door wrote it (lib/dimensions/value-events.ts): a PATCH that renames and
  archives emits both. previous_name is the name before a rename; None on every other event."""

  dimension_value: DimensionValueSnapshot
  previous_name: str | None


@_event("dimension_value.created")
class DimensionValueCreated(DimensionValueEventPayload):
  pass


@_event("dimension_value.renamed")
class DimensionValueRenamed(DimensionValueEventPayload):
  pass


@_event("dimension_value.archived")
class DimensionValueArchived(DimensionValueEventPayload):
  pass


@_event("dimension_value.unarchived")
class DimensionValueUnarchived(DimensionValueEventPayload):
  pass


# ── Supplier invoices ────────────────────────────────────────────────────────────────────────────────────────────


@_event("supplier_invoice.registered")
class SupplierInvoiceRegistered(EventPayload):
  supplier_invoice: Entity


@_event("supplier_invoice.approved")
class SupplierInvoiceApproved(EventPayload):
  supplier_invoice: Entity


@_event("supplier_invoice.paid")
class SupplierInvoicePaid(EventPayload):
  supplier_invoice: Entity
  payment_amount: Decimal


@_event("supplier_invoice.credited")
class SupplierInvoiceCredited(EventPayload):
  supplier_invoice: Entity
  credit_note: Entity


@_event("supplier_invoice.uncredited")
class SupplierInvoiceUncredited(EventPayload):
  supplier_invoice: Entity
  reversed_credit_note_id: str
  reversal_entry_id: str | None


@_event("invoice.match_confirmed")
class InvoiceMatchConfirmed(EventPayload):
  invoice: Entity
  transaction: Entity


@_event("supplier_invoice.match_confirmed")
class SupplierInvoiceMatchConfirmed(EventPayload):
  supplier_invoice: Entity
  transaction: Entity


@_event("supplier_invoice.confirmed")
class SupplierInvoiceConfirmed(EventPayload):
  inbox_item: Entity
  supplier_invoice: Entity


# ── Salary ───────────────────────────────────────────────────────────────────────────────────────────────────────


@_event("employee.created")
class EmployeeCreated(EventPayload):
  """An employee registered, from every door. Ids only, never personal data. Internal: not persisted to event_log and
  not a public webhook; the suggestion detectors listen to it."""

  employee_id: str


@_event("salary_run.created")
class SalaryRunCreated(EventPayload):
  salary_run_id: str
  period_year: int
  period_month: int


@_event("salary_run.approved")
class SalaryRunApproved(EventPayload):
  salary_run_id: str
  approved_by: str


@_event("salary_run.approval_reverted")
class SalaryRunApprovalReverted(EventPayload):
  salary_run_id: str
  reverted_by: str
  deleted_agi_declaration_id: str | None


@_event("salary_run.booked")
class SalaryRunBooked(EventPayload):
  salary_run_id: str
  entry_ids: list[str]


@_event("agi.generated")
class AgiGenerated(EventPayload):
  agi_id: str
  period_year: int
  period_month: int


# ── Bolagsverket: digital inlämning av årsredovisning ────────────────────────────────────────────────────────────


@_event("arsredovisning.uploaded")
class ArsredovisningUploaded(EventPayload):
  submission_id: str
  fiscal_period_id: str
  idnummer: str
  environment: Literal["test", "accept", "prod"]


class _ArsredovisningCaseEvent(EventPayload):
  # The user who filed, None once they are deleted.
  user_id: IdStr | None  # type: ignore[assignment]


@_event("arsredovisning.status_changed")
class ArsredovisningStatusChanged(_ArsredovisningCaseEvent):
  submission_id: str
  fiscal_period_id: str | None
  previous_status: str
  status: str
  bolagsverket_status: str


@_event("arsredovisning.registered")
class ArsredovisningRegistered(_ArsredovisningCaseEvent):
  submission_id: str
  fiscal_period_id: str | None


@_event("arsredovisning.forelagd")
class ArsredovisningForelagd(_ArsredovisningCaseEvent):
  submission_id: str
  fiscal_period_id: str | None


# ── Skatteverket: skattekonto ────────────────────────────────────────────────────────────────────────────────────


@_event("skattekonto.synced")
class SkattekontoSynced(EventPayload):
  booked: int
  upcoming: int
  balance_skv: Decimal
  balance_kfm: Decimal


@_event("skattekonto.balance.changed")
class SkattekontoBalanceChanged(EventPayload):
  previous_balance: Decimal
  current_balance: Decimal


@_event("skattekonto.transaction.upcoming")
class SkattekontoTransactionUpcoming(EventPayload):
  transaktionsdatum: str
  forfallodatum: str
  transaktionstext: str
  belopp_skatteverket: Decimal


@_event("skattekonto.connection.expired")
class SkattekontoConnectionExpired(EventPayload):
  reason: Literal["REFRESH_EXHAUSTED", "SESSION_EXPIRED", "TOKEN_CORRUPTED"]


# ── Company and account lifecycle ────────────────────────────────────────────────────────────────────────────────


@_event("company.deleted")
class CompanyDeleted(EventPayload):
  wire_tail = ("companyId", "userId", "archivedAt")

  archived_at: str


@_event("company.accounting_framework_changed")
class CompanyAccountingFrameworkChanged(EventPayload):
  """The K2/K3 framework of a räkenskapsår changed (BFNAR 2012:4): a change of accounting principle. fiscal_period_id
  is None when the company had no fiscal year and only its default changed. Internal: persisted to event_log, not a
  public webhook."""

  wire_tail = ()
  wire_head: ClassVar[tuple[str, ...]] = ("companyId", "userId")

  fiscal_period_id: str | None
  framework: Literal["k2", "k3"]
  previous_framework: Literal["k2", "k3"] | None
  cascaded_period_ids: list[str]
  k3_to_k2: bool


@_event("account.deleted")
class AccountDeleted(EventPayload):
  """No company: the TS payload is `{ userId, deletedAt }`."""

  wire_tail = ("userId", "deletedAt")

  company_id: None = None  # type: ignore[assignment]
  deleted_at: str


# ── MCP telemetry and agent feedback ─────────────────────────────────────────────────────────────────────────────


@_event("mcp.tool_called")
class McpToolCalled(EventPayload):
  tool: str
  required_scope: str | None
  # How the call picked its company. Optional so older emitters and stored rows stay valid.
  company_selection: Literal["default", "explicit", "operation", "scope", "none"] | None = None
  actor_type: McpActorType
  actor_id: str | None
  actor_label: str | None
  latency_ms: Number
  success: bool
  is_error: bool
  error_code: str | None
  error_kind: (
    Literal[
      "execution",
      "scope_denied",
      "capability_denied",
      "company_access_denied",
      "invalid_arguments",
      "unknown_tool",
      "test_key_write_blocked",
      "unattended_write_blocked",
      "bridge_refused",
      "package_off",
      "rate_limited",
    ]
    | None
  )
  error_message: str | None
  error_detail: str | None
  error_cause: str | None
  request_id: str | int | None
  trace_id: str | None
  """W3C trace-id of the message: the trace_id the rows it wrote carry. Older rows lack it."""
  session_id: str | None
  client: str | None
  """Distribution marker (X-Accounted-Client, legacy X-Gnubok-Client, or ?client=); without a marker, derived from the
  OAuth provider, clientInfo or User-Agent. Telemetry only, never identity or authz."""
  client_name: str | None = None
  """Sanitized raw client name when the derived label is 'other' (<= 64 chars)."""
  client_source: McpClientSource | None = None
  """Which fallback derived `client`; absent when the marker set it."""


@_event("mcp.tools_list_called")
class McpToolsListCalled(EventPayload):
  tool_count: int
  actor_type: McpActorType
  actor_id: str | None
  actor_label: str | None
  latency_ms: Number
  request_id: str | int | None
  session_id: str | None
  client: str | None
  client_name: str | None = None
  client_source: McpClientSource | None = None


@_event("mcp.resource_read")
class McpResourceRead(EventPayload):
  uri: str
  kind: Literal["widget", "skill", "data", "unknown"]
  success: bool
  error_code: str | None
  latency_ms: Number
  actor_type: McpActorType
  actor_id: str | None
  actor_label: str | None
  request_id: str | int | None
  session_id: str | None
  client: str | None
  client_name: str | None = None
  client_source: McpClientSource | None = None


@_event("mcp.workflow_started")
class McpWorkflowStarted(EventPayload):
  slug: str
  """load_skill: 'month-end-close'; get_task: 'task/vat', 'skill/<slug>', 'agent/<slug>', 'agent/own'."""
  session_id: str | None
  actor_type: McpActorType
  actor_id: str | None
  actor_label: str | None


@_event("mcp.skill_loaded")
class McpSkillLoaded(EventPayload):
  slug: str
  tier: Literal["workflow", "horizontal", "vertical", "modifier", "community", "own"]
  body_hash: str | None = None
  version: int | None = None
  found: Literal[True] | None = None
  """Always true here; misses are mcp.skill_not_found. Optional: older rows lack it."""
  session_id: str | None
  actor_type: McpActorType
  actor_id: str | None
  actor_label: str | None
  client: str | None = None
  """As on mcp.tool_called; optional: older rows lack it."""
  client_name: str | None = None
  client_source: McpClientSource | None = None


@_event("mcp.skill_not_found")
class McpSkillNotFound(EventPayload):
  """A gnubok_load_skill call whose slug matched no skill, kept apart from mcp.skill_loaded (whose rows are read back as
  retrieval evidence)."""

  slug: str
  """The requested slug, trimmed, <= 200 chars."""
  found: Literal[False]
  session_id: str | None
  actor_type: McpActorType
  actor_id: str | None
  actor_label: str | None
  client: str | None
  client_name: str | None = None
  client_source: McpClientSource | None = None


@_event("mcp.tool_searched")
class McpToolSearched(EventPayload):
  """One gnubok_search_tools call (either alias, direct or bridged): the query and what ranked first. The only tool
  whose argument text is recorded."""

  query: str
  """As sent, trimmed, <= 200 chars; '' lists every tool."""
  detail: Literal["name", "summary", "full"]
  top_hits: list[str]
  """Canonical tool ids in rank order, <= 5."""
  hit_count: int
  """Every tool that matched (total_matched), not just the returned page."""
  session_id: str | None
  actor_type: McpActorType
  actor_id: str | None
  actor_label: str | None
  client: str | None
  client_name: str | None = None
  client_source: McpClientSource | None = None


@_event("mcp.next_hint_followed")
class McpNextHintFollowed(EventPayload):
  from_tool: str
  to_tool: str
  session_id: str | None
  actor_type: McpActorType
  actor_id: str | None
  actor_label: str | None


# ── Collections ──────────────────────────────────────────────────────────────────────────────────────────────────
# An invoice handed over to the company's collections provider, its stage moving, and the case closing. Ids and stages
# only: nothing about the debtor travels on the bus. user_id is the person who acted, or, for a change the sync read
# from the provider, the person who handed the invoice over.


class _CollectionCaseEvent(EventPayload):
  wire_tail = ("companyId", "userId")

  case_id: str
  invoice_id: str
  stage: str


@_event("collection.case_opened")
class CollectionCaseOpened(_CollectionCaseEvent):
  origin: Literal["handover", "batch", "distribution"]


@_event("collection.case_updated")
class CollectionCaseUpdated(_CollectionCaseEvent):
  previous_stage: str
  close_reason: str | None


@_event("collection.case_closed")
class CollectionCaseClosed(_CollectionCaseEvent):
  previous_stage: str
  close_reason: str | None


# ── The question list ────────────────────────────────────────────────────────────────────────────────────────────
# A question filed for a company, answered, closed without an answer, and opened again by an undo; and a staged
# operation linked to a question (prepared). Ids and state only: the text of a question, its options, its evidence and
# the text of an answer never travel on the bus. `status` is the question's status after the write; `created_at` is
# when it was filed and `answered_at` when it was answered or closed; `answered_via` is the door the answer or the
# close came through; `operation_id` is the pending operation that was linked. user_id is the person behind the write,
# None when there is none. Public: listed in the webhook catalogue, so delivered to webhooks and persisted to
# event_log.


class _CompanyQuestionEvent(EventPayload):
  user_id: IdStr | None  # type: ignore[assignment]

  question_id: str


@_event("company_question.filed")
class CompanyQuestionFiled(_CompanyQuestionEvent):
  status: Literal["open"]
  created_at: str


@_event("company_question.answered")
class CompanyQuestionAnswered(_CompanyQuestionEvent):
  status: Literal["answered"]
  answered_via: str | None
  answered_at: str | None


@_event("company_question.closed")
class CompanyQuestionClosed(_CompanyQuestionEvent):
  status: Literal["closed"]
  close_reason: QuestionCloseReason
  answered_via: str | None
  answered_at: str | None


@_event("company_question.reopened")
class CompanyQuestionReopened(_CompanyQuestionEvent):
  status: Literal["open"]
  created_at: str


@_event("company_question.prepared")
class CompanyQuestionPrepared(_CompanyQuestionEvent):
  operation_id: str


@_event("agent.feedback")
class AgentFeedback(EventPayload):
  context: str
  sentiment: Literal["positive", "negative", "neutral"]
  suggestion: str | None
  tool_name: str | None
  skill_slug: str | None
  session_id: str | None
  actor_type: McpActorType
  actor_id: str | None
  actor_label: str | None


CORE_EVENT_TYPES: tuple[str, ...] = tuple(EVENT_PAYLOADS)
"""Every CoreEventType."""
