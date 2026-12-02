"""Core event types (port of src/lib/events/types.ts): the 85 events of the in-process bus, one pydantic payload model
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


class EventPayload(BaseModel):
  model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, frozen=True, arbitrary_types_allowed=True)

  event_type: ClassVar[str]

  user_id: IdStr
  company_id: IdStr

  # Where the TS payload literal put the actor and tenant keys: after the event's own fields.
  wire_tail: ClassVar[tuple[str, ...]] = ("userId", "companyId")

  def to_wire(self) -> dict[str, Any]:
    """The payload object as the TS emitter built it (camelCase keys, unset optionals absent, the event's own fields
    first and `userId`, `companyId` last, as types.ts declares them)."""
    dumped = self.model_dump(mode="python", by_alias=True, exclude_unset=True)
    ordered = {k: v for k, v in dumped.items() if k not in self.wire_tail}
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


@_event("invoice.paid")
class InvoicePaid(EventPayload):
  invoice: Entity
  payment_amount: Decimal
  payment_date: str


@_event("credit_note.created")
class CreditNoteCreated(EventPayload):
  credit_note: Entity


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


@_event("bank_connection.cash_account_mirror_failed")
class BankConnectionCashAccountMirrorFailed(EventPayload):
  connection_id: str
  bank_name: str | None
  account_uid: str
  ledger_account: str
  currency: str
  reason: str


@_event("bank_connection.sync_failed")
class BankConnectionSyncFailed(EventPayload):
  connection_id: str
  bank_name: str | None
  provider: Literal["enable_banking", "accounted_connect"]
  trigger: Literal["agent", "cron", "manual"]
  error_class: Literal["session_expired", "bank_unavailable", "rate_limited", "connector", "unknown"]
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


# ── Receipts ─────────────────────────────────────────────────────────────────────────────────────────────────────


@_event("receipt.extracted")
class ReceiptExtracted(EventPayload):
  receipt: Entity
  document_id: str | None
  confidence: Number


@_event("receipt.matched")
class ReceiptMatched(EventPayload):
  receipt: Entity
  transaction: Entity
  confidence: Number
  auto_matched: bool


@_event("receipt.confirmed")
class ReceiptConfirmed(EventPayload):
  receipt: Entity
  business_total: Decimal
  private_total: Decimal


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


@_event("supplier_invoice.received")
class SupplierInvoiceReceived(EventPayload):
  inbox_item: Entity


@_event("supplier_invoice.extracted")
class SupplierInvoiceExtracted(EventPayload):
  inbox_item: Entity
  confidence: Number


@_event("supplier_invoice.confirmed")
class SupplierInvoiceConfirmed(EventPayload):
  inbox_item: Entity
  supplier_invoice: Entity


# ── Salary ───────────────────────────────────────────────────────────────────────────────────────────────────────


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


@_event("agi.submitted")
class AgiSubmitted(EventPayload):
  salary_run_id: str
  period_year: int
  period_month: int


# ── Bolagsverket: digital inlämning av årsredovisning ────────────────────────────────────────────────────────────


@_event("arsredovisning.uploaded")
class ArsredovisningUploaded(EventPayload):
  submission_id: str
  fiscal_period_id: str
  idnummer: str
  environment: Literal["test", "accept", "prod"]


@_event("arsredovisning.status_changed")
class ArsredovisningStatusChanged(EventPayload):
  submission_id: str
  fiscal_period_id: str | None
  previous_status: str
  status: str
  bolagsverket_status: str


@_event("arsredovisning.registered")
class ArsredovisningRegistered(EventPayload):
  submission_id: str
  fiscal_period_id: str | None


@_event("arsredovisning.forelagd")
class ArsredovisningForelagd(EventPayload):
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
  """A räkenskapsår's K2/K3 framework changed (api.companies.accounting_framework_change); added at the f55bc8614 pin
  by tenancy.delta.01, which emits it."""

  wire_tail = ("companyId", "userId", "fiscalPeriodId", "framework", "previousFramework", "cascadedPeriodIds", "k3ToK2")

  fiscal_period_id: IdStr | None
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
    ]
    | None
  )
  error_message: str | None
  error_detail: str | None
  error_cause: str | None
  request_id: str | int | None
  session_id: str | None
  client: str | None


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


@_event("mcp.workflow_started")
class McpWorkflowStarted(EventPayload):
  slug: str
  session_id: str | None
  actor_type: McpActorType
  actor_id: str | None
  actor_label: str | None


@_event("mcp.workflow_completed")
class McpWorkflowCompleted(EventPayload):
  slug: str
  session_id: str | None
  outcome: Literal["success", "abandoned", "failed"]
  steps_completed: int | None
  duration_ms: Number | None
  actor_type: McpActorType
  actor_id: str | None
  actor_label: str | None


@_event("mcp.skill_loaded")
class McpSkillLoaded(EventPayload):
  slug: str
  tier: Literal["workflow", "horizontal", "vertical", "modifier", "community", "own"]
  body_hash: str | None = None
  version: int | None = None
  session_id: str | None
  actor_type: McpActorType
  actor_id: str | None
  actor_label: str | None


@_event("mcp.next_hint_followed")
class McpNextHintFollowed(EventPayload):
  from_tool: str
  to_tool: str
  session_id: str | None
  actor_type: McpActorType
  actor_id: str | None
  actor_label: str | None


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
