"""The full-archive (säkerhetsbackup) table contract from src/lib/reports/full-archive-export.ts.

Stub (PLAN 4.10, RULINGS 2026-11-15 #1): the three lists are copied verbatim from the TS so the coverage guards in
tests/integrity/test_pg_full_archive_coverage.py run before reports lands. Reports owns this module and ports the
archive builder around them; the values are pinned to the TS by tests/parity/platform/test_parity_full_archive.py.
The TS keeps the rationale for each entry in its comments.

Every public table with a company_id column must be in MASTER_DATA_DUMP_TABLES, ARCHIVE_COVERED_ELSEWHERE_TABLES or
ARCHIVE_EXCLUDED_TABLES (with the reason), so a migration adding a company-scoped table fails the coverage test until
its author decides its place in the backup.
"""

from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


@dataclass(frozen=True, slots=True)
class Via:
  """A child table without company_id: fetched by the parent's ids for the company, through `fk IN (...)` chunks."""

  parent: str
  fk: str


@dataclass(frozen=True, slots=True)
class Denormalize:
  """Parent columns copied onto every child row as `<prefix><column>` (the line's money unit). Additive only."""

  prefix: str
  columns: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MasterDataTableSpec:
  """MasterDataTableSpec: one table dumped as JSON under `data/` in the scope='all' backup.

  page_key is the unique paging/dedupe key (None means 'id'); columns a narrow select list (None means `*`)."""

  name: str
  file: str
  order_by: str | None = None
  page_key: str | None = None
  via: Via | None = None
  columns: str | None = None
  denormalize: Denormalize | None = None


MASTER_DATA_DUMP_TABLES: Final[tuple[MasterDataTableSpec, ...]] = (
  MasterDataTableSpec(name="sie_import_chunks", file="sie_import_chunks.json", order_by="created_at"),
  MasterDataTableSpec(name="sie_duplicate_repair_items", file="sie_duplicate_repair_items.json", order_by="created_at"),
  MasterDataTableSpec(name="customers", file="customers.json", order_by="created_at"),
  MasterDataTableSpec(name="suppliers", file="suppliers.json", order_by="created_at"),
  MasterDataTableSpec(name="parties", file="parties.json", order_by="created_at"),
  MasterDataTableSpec(name="party_facts", file="party_facts.json", order_by="recorded_at"),
  MasterDataTableSpec(name="party_identities", file="party_identities.json", order_by="created_at"),
  MasterDataTableSpec(name="counterparty_aliases", file="counterparty_aliases.json", order_by="created_at"),
  MasterDataTableSpec(name="party_decisions", file="party_decisions.json", order_by="created_at"),
  MasterDataTableSpec(name="articles", file="articles.json", order_by="created_at"),
  MasterDataTableSpec(name="invoices", file="invoices.json", order_by="invoice_date"),
  MasterDataTableSpec(
    name="invoice_items",
    file="invoice_items.json",
    via=Via(parent="invoices", fk="invoice_id"),
    denormalize=Denormalize(prefix="invoice_", columns=("currency", "exchange_rate")),
  ),
  MasterDataTableSpec(name="migration_source_records", file="migration_source_records.json"),
  MasterDataTableSpec(name="invoice_payments", file="invoice_payments.json", order_by="payment_date"),
  MasterDataTableSpec(name="invoice_reminders", file="invoice_reminders.json"),
  MasterDataTableSpec(name="invoice_deliveries", file="invoice_deliveries.json", order_by="created_at"),
  MasterDataTableSpec(name="peppol_deliveries", file="peppol_deliveries.json", order_by="created_at"),
  MasterDataTableSpec(name="peppol_delivery_events", file="peppol_delivery_events.json", order_by="created_at"),
  MasterDataTableSpec(name="peppol_delivery_evidence", file="peppol_delivery_evidence.json", order_by="created_at"),
  MasterDataTableSpec(name="peppol_registrations", file="peppol_registrations.json", order_by="created_at"),
  MasterDataTableSpec(name="peppol_inbound_documents", file="peppol_inbound_documents.json", order_by="received_at"),
  MasterDataTableSpec(name="recurring_invoice_schedules", file="recurring_invoice_schedules.json"),
  MasterDataTableSpec(name="supplier_invoices", file="supplier_invoices.json", order_by="invoice_date"),
  MasterDataTableSpec(
    name="supplier_invoice_items",
    file="supplier_invoice_items.json",
    via=Via(parent="supplier_invoices", fk="supplier_invoice_id"),
    denormalize=Denormalize(prefix="supplier_invoice_", columns=("currency", "exchange_rate")),
  ),
  MasterDataTableSpec(name="supplier_invoice_payments", file="supplier_invoice_payments.json"),
  MasterDataTableSpec(name="supplier_payment_batches", file="supplier_payment_batches.json", order_by="created_at"),
  MasterDataTableSpec(name="supplier_payment_batch_items", file="supplier_payment_batch_items.json", order_by="created_at"),
  MasterDataTableSpec(
    name="invoice_inbox_items",
    file="invoice_inbox_items.json",
    order_by="created_at",
    columns="id, created_at, source, status, document_id, matched_transaction_id, created_journal_entry_id, created_supplier_invoice_id, channel_context",
  ),
  MasterDataTableSpec(name="document_classifications", file="document_classifications.json", order_by="created_at"),
  MasterDataTableSpec(name="document_extractions", file="document_extractions.json", order_by="created_at"),
  MasterDataTableSpec(name="activities", file="activities.json", order_by="started_at"),
  MasterDataTableSpec(name="document_links", file="document_links.json", order_by="created_at"),
  MasterDataTableSpec(name="agreements", file="agreements.json", order_by="created_at"),
  MasterDataTableSpec(name="agreement_obligations", file="agreement_obligations.json", order_by="due_on"),
  MasterDataTableSpec(name="company_facts", file="company_facts.json", order_by="sys_from"),
  MasterDataTableSpec(name="receipts", file="receipts.json", order_by="receipt_date"),
  MasterDataTableSpec(
    name="receipt_line_items",
    file="receipt_line_items.json",
    via=Via(parent="receipts", fk="receipt_id"),
    denormalize=Denormalize(prefix="receipt_", columns=("currency",)),
  ),
  MasterDataTableSpec(name="transactions", file="transactions.json", order_by="date"),
  MasterDataTableSpec(name="webshop_orders", file="webshop_orders.json", order_by="order_date"),
  MasterDataTableSpec(name="sales_orders", file="sales_orders.json", order_by="order_date"),
  MasterDataTableSpec(name="sales_order_items", file="sales_order_items.json", order_by="created_at"),
  MasterDataTableSpec(name="webshop_store_settings", file="webshop_store_settings.json"),
  MasterDataTableSpec(name="transaction_voucher_links", file="transaction_voucher_links.json"),
  MasterDataTableSpec(name="bank_file_imports", file="bank_file_imports.json", order_by="created_at"),
  MasterDataTableSpec(name="register_import_runs", file="register_import_runs.json", order_by="created_at"),
  MasterDataTableSpec(name="cash_accounts", file="cash_accounts.json"),
  MasterDataTableSpec(name="invoice_payee_defaults", file="invoice_payee_defaults.json"),
  MasterDataTableSpec(name="mapping_rules", file="mapping_rules.json"),
  MasterDataTableSpec(name="categorization_templates", file="categorization_templates.json"),
  MasterDataTableSpec(name="booking_template_library", file="booking_template_library.json"),
  MasterDataTableSpec(name="skattekonto_rules", file="skattekonto_rules.json"),
  MasterDataTableSpec(name="employees", file="employees.json", order_by="created_at"),
  MasterDataTableSpec(name="employee_benefits", file="employee_benefits.json", order_by="created_at"),
  MasterDataTableSpec(name="employee_recurring_lines", file="employee_recurring_lines.json", order_by="created_at"),
  MasterDataTableSpec(name="salary_runs", file="salary_runs.json", order_by="created_at"),
  MasterDataTableSpec(name="salary_run_employees", file="salary_run_employees.json", order_by="created_at"),
  MasterDataTableSpec(name="salary_line_items", file="salary_line_items.json", order_by="created_at"),
  MasterDataTableSpec(name="salary_absence_days", file="salary_absence_days.json"),
  MasterDataTableSpec(name="employee_opening_balances", file="employee_opening_balances.json"),
  MasterDataTableSpec(name="employee_vacation_balances", file="employee_vacation_balances.json"),
  MasterDataTableSpec(name="vacation_year_closures", file="vacation_year_closures.json"),
  MasterDataTableSpec(name="salary_worked_days", file="salary_worked_days.json"),
  MasterDataTableSpec(name="salary_payslip_links", file="salary_payslip_links.json"),
  MasterDataTableSpec(name="salary_payment_files", file="salary_payment_files.json", order_by="generated_at"),
  MasterDataTableSpec(name="shift_premium_rules", file="shift_premium_rules.json"),
  MasterDataTableSpec(name="agi_declarations", file="agi_declarations.json", order_by="created_at"),
  MasterDataTableSpec(name="mileage_trips", file="mileage_trips.json", order_by="trip_date"),
  MasterDataTableSpec(name="expense_claims", file="expense_claims.json", order_by="expense_date"),
  MasterDataTableSpec(name="expense_payout_batches", file="expense_payout_batches.json", order_by="payout_date"),
  MasterDataTableSpec(name="assets", file="assets.json", order_by="created_at"),
  MasterDataTableSpec(name="depreciation_schedules", file="depreciation_schedules.json", order_by="created_at"),
  MasterDataTableSpec(name="accrual_schedules", file="accrual_schedules.json", order_by="created_at"),
  MasterDataTableSpec(name="accrual_schedule_installments", file="accrual_schedule_installments.json", order_by="created_at"),
  MasterDataTableSpec(name="dimensions", file="dimensions.json", order_by="created_at"),
  MasterDataTableSpec(name="dimension_values", file="dimension_values.json", order_by="created_at"),
  MasterDataTableSpec(name="cost_centers", file="cost_centers.json", order_by="created_at"),
  MasterDataTableSpec(name="projects", file="projects.json", order_by="created_at"),
  MasterDataTableSpec(name="account_dimension_rules", file="account_dimension_rules.json"),
  MasterDataTableSpec(name="voucher_gap_explanations", file="voucher_gap_explanations.json", order_by="created_at"),
  MasterDataTableSpec(name="journal_entry_rattelse_log", file="journal_entry_rattelse_log.json", order_by="created_at"),
  MasterDataTableSpec(name="account_reconciliations", file="account_reconciliations.json", order_by="signed_at"),
  MasterDataTableSpec(name="bokslut_checklist_items", file="bokslut_checklist_items.json", order_by="updated_at", page_key="item_key"),
  MasterDataTableSpec(name="journal_entry_no_doc_required", file="journal_entry_no_doc_required.json", page_key="journal_entry_id"),
  MasterDataTableSpec(name="rot_rut_payout_requests", file="rot_rut_payout_requests.json", order_by="created_at"),
  MasterDataTableSpec(
    name="rot_rut_payout_request_items", file="rot_rut_payout_request_items.json", via=Via(parent="rot_rut_payout_requests", fk="request_id")
  ),
  MasterDataTableSpec(name="fiscal_period_tax_adjustments", file="fiscal_period_tax_adjustments.json", order_by="created_at"),
  MasterDataTableSpec(name="tax_assessment_notices", file="tax_assessment_notices.json", order_by="created_at"),
  MasterDataTableSpec(name="arsredovisning_narratives", file="arsredovisning_narratives.json"),
  MasterDataTableSpec(name="annual_report_profiles", file="annual_report_profiles.json", order_by="created_at"),
  MasterDataTableSpec(name="annual_report_versions", file="annual_report_versions.json", order_by="created_at"),
  MasterDataTableSpec(name="annual_report_validation_runs", file="annual_report_validation_runs.json", order_by="created_at"),
  MasterDataTableSpec(name="arsredovisning_signature_requests", file="arsredovisning_signature_requests.json", order_by="created_at"),
  MasterDataTableSpec(name="arsredovisning_submissions", file="arsredovisning_submissions.json"),
  MasterDataTableSpec(name="kontantmetod_cutoff_entries", file="kontantmetod_cutoff_entries.json", order_by="created_at"),
  MasterDataTableSpec(name="company_settings", file="company_settings.json"),
)

# Company-scoped tables whose content reaches the archive through another section, so they are not in the dump.
ARCHIVE_COVERED_ELSEWHERE_TABLES: Final = MappingProxyType(
  {
    "journal_entries": "sie/<period>.se + rapporter/<period>/grundbok.json",
    "fiscal_periods": "revision/systemdokumentation.json + SIE #RAR",
    "chart_of_accounts": "revision/systemdokumentation.json (kontoplan)",
    "voucher_sequences": "revision/systemdokumentation.json (verifikationsserier)",
    "audit_log": "revision/behandlingshistorik.json",
    "document_attachments": "dokument/ + dokument/manifest.json",
    "account_reconciliation_attachments": "bilagor/ + bilagor/manifest.json",
    "sie_imports": "sie/imports.json + sie/original/",
    "sie_account_mappings": "sie/account_mappings.json",
  }
)

# Company-scoped tables deliberately kept out of the archive, with the reason: platform state, secrets, telemetry and
# re-fetchable mirrors do not belong in a portable räkenskapsinformation backup.
ARCHIVE_EXCLUDED_TABLES: Final = MappingProxyType(
  {
    "bokio_supplier_completion_work": "opt-in provider recovery scheduling and leases; no accounting content",
    "bokio_supplier_completion_entries": "retry receipts; completed invoices, source identities and processing history are exported separately",
    "invoice_completion_work": "provider scan cursors and scheduling leases; no accounting content",
    "invoice_completion_entries": "re-fetchable matching evidence and retry receipts; completed invoices and processing history are exported separately",
    "sie_period_read_leases": "short-lived coordination leases; no accounting content",
    "peppol_access": "platform access grant (status, sending cap); no bookkeeping content",
    "peppol_alerts": (
      "which Peppol problems the health check already mailed about (dedupe claims); the deliveries and inbound documents themselves are exported"
    ),
    "agent_conversations": "AI assistant state, not räkenskapsinformation",
    "agent_memory": "AI assistant state, not räkenskapsinformation",
    "agent_profiles": "AI assistant state, not räkenskapsinformation",
    "company_skills": "Company/team AI instructions; proposal provenance is retained in pending_operations and audit_log",
    "company_agent_knowledge": "which knowledge packs each AI agent carries for the company; configuration, not räkenskapsinformation",
    "community_feedback": "upvotes on shared community agent instructions; not räkenskapsinformation",
    "api_keys": "secrets",
    "api_key_companies": "per-key company allowlist (API access control), not räkenskapsinformation",
    "bank_connections": "PSD2 connection state and tokens, not portable",
    "bolagsverket_avtal_acceptances": "service agreement acceptance state",
    "bolagsverket_subscriptions": "integration subscription state",
    "booking_template_hidden": "per-company UI preference (hidden system templates); no bookkeeping content",
    "booking_template_usage": "usage telemetry",
    "calendar_feeds": "feed tokens (secrets)",
    "capability_grants": "entitlement state",
    "categorize_calibration_samples": "anonymous auto-booking confidence telemetry; no company_id since 20260922173222, so nothing company-scoped to archive",
    "transaction_assistant_reads": "the assistant's proposal for an unbooked transaction, recomputed on demand; no bookkeeping content",
    "chat_messages": "AI assistant state, not räkenskapsinformation",
    "chat_sessions": "AI assistant state, not räkenskapsinformation",
    "company_capability_config": "entitlement state",
    "company_inbound_domains": "inbound-mail infrastructure",
    "company_inboxes": "inbound-mail infrastructure",
    "company_sending_domains": "outbound-mail infrastructure (sender domain verification state)",
    "company_invitations": "membership state, meaningless outside the platform",
    "company_members": "membership state, meaningless outside the platform",
    "company_subscriptions": "billing state",
    "deadlines": "regenerable operational calendar state",
    "dimension_retag_log": "operation log",
    "document_pages": "page text derived from the originals in dokument/; re-readable",
    "document_jobs": "pipeline queue state (read, classify and extract jobs); no bookkeeping content",
    "arkiv_findings": "nightly lint findings, recomputed from the archive and the settings; no bookkeeping content",
    "arkiv_autonomy": "audit tallies per document type, recomputed nightly from activities",
    "arkiv_graph_snapshots": (
      "the last build of the company graph, recomputed from the ledger, the agreements, the documents and the facts; no content of its own"
    ),
    "arkiv_usage_daily": "daily counts of what the pipeline read and answered for the company; operational, not räkenskapsinformation",
    "ai_usage_events": "token counts per model call, kept internally to see what AI costs; operational, not räkenskapsinformation",
    "document_integrity_checks": (
      "WORM verification log (SHA-256 recompute outcomes); failures reach the archive via audit_log in revision/behandlingshistorik.json"
    ),
    "email_change_requests": "per-user in-flight login-email change claim (migration 20260903083000); gates token re-issue, not räkenskapsinformation",
    "event_log": "30-day TTL event bus log",
    "extension_data": "extension runtime state (includes this backup's own state)",
    "idempotency_keys": "infrastructure",
    "sandbox_seed_attempts": "infrastructure: disposable demo seed coordination, no accounting records",
    "inbox_rate_counters": "infrastructure",
    "mail_connections": "mailbox OAuth grants (live refresh tokens), not portable. The receipts they find are archived as documents.",
    "migration_jobs": "provider worker leases and cursors tied to nonportable provider consents",
    "migration_job_chunks": "encrypted provider replay snapshots and worker receipts; imported documents are archived in their registers",
    "mcp_tasks": "MCP task handles: transient tool-call state with a 1-hour TTL",
    "metered_events": "billing telemetry",
    "notice_dismissals": "per-user UI notice dismissal state, not räkenskapsinformation",
    "oauth_flows": (
      "in-flight browser OAuth flow state (migration 20260907120000): state, origin, encrypted PKCE "
      + "verifier and handoff; consumed by the callback, not räkenskapsinformation"
    ),
    "notification_log": "notification dedup log",
    "operations": "staged-operation workflow state",
    "payment_match_log": "derived matching log",
    "pending_operations": "staged-operation workflow state",
    "processing_history": "internal processing log; behandlingshistorik exports from audit_log",
    "provider_consents": "consent tokens, not portable",
    "salary_payslip_deliveries": "delivery log",
    "skattekonto_file_imports": "import log for the skattekonto mirror below; the statement is re-downloadable from Skatteverket",
    "skattekonto_transactions": "mirror of Skatteverket skattekonto, re-fetchable at source",
    "skatteverket_api_audit_log": "integration audit log",
    "skatteverket_company_connections": "integration connection state",
    "skatteverket_tokens": "secrets",
    "stripe_connections": "Stripe OAuth state (secrets)",
    "stripe_payment_events": "mirror of Stripe data, re-fetchable at source",
    "stripe_payouts": "mirror of Stripe data, re-fetchable at source",
    "webhook_deliveries": "automation delivery log",
    "whatsapp_conversations": "WhatsApp bot conversation state (company_id is only a which-company pin); receipts live in document_attachments",
    "webhooks": "automation config with signing secrets",
    "woocommerce_connections": "WooCommerce connection state (encrypted API secrets)",
    "shopify_connections": "Shopify connection state (encrypted API secrets)",
    "zettle_connections": "Zettle connection state (encrypted OAuth refresh token)",
  }
)


type ArchiveScope = Literal["period", "all"]


@dataclass(frozen=True, slots=True)
class ArchiveSizeEstimate:
  total_bytes: int
  document_bytes: int
  document_count: int


async def estimate_archive_size(session: AsyncSession, company_id: UUID, scope: ArchiveScope, period_id: UUID | None = None) -> ArchiveSizeEstimate:
  """Pre-flight size of the archive zip (src/lib/reports/full-archive-export.ts:estimateArchiveSize): the documents'
  bytes plus the fixed overhead of the SIE file and reports. The MCP tool gnubok_audit_package (mcp_tools platform)
  answers its estimate_only path from this."""
  raise PortStub("src/lib/reports/full-archive-export.ts:estimateArchiveSize")


async def generate_full_archive(
  session: AsyncSession, company_id: UUID, *, scope: ArchiveScope, period_id: UUID | None = None, include_documents: bool = True
) -> bytes:
  """The säkerhetsbackup / revisionspaket zip (src/lib/reports/full-archive-export.ts:generateFullArchive): SIE-4,
  reports, receipts, audit log and voucher gaps for one fiscal period (scope 'period') or everything (scope 'all'),
  under a SIE period-read lease."""
  raise PortStub("src/lib/reports/full-archive-export.ts:generateFullArchive")
