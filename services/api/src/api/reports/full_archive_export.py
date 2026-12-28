"""The full-archive (säkerhetsbackup) table contract from src/lib/reports/full-archive-export.ts.

Stub (PLAN 4.10, RULINGS 2026-11-15 #1): the three lists are copied verbatim from the TS so the coverage guards in
tests/integrity/test_pg_full_archive_coverage.py run before reports lands. Reports owns this module and ports the
archive builder around them; the values are pinned to the TS by tests/parity/platform/test_parity_full_archive.py.
The TS keeps the rationale for each entry in its comments.

Every public table with a company_id column must be in MASTER_DATA_DUMP_TABLES, ARCHIVE_COVERED_ELSEWHERE_TABLES or
ARCHIVE_EXCLUDED_TABLES (with the reason), so a migration adding a company-scoped table fails the coverage test until
its author decides its place in the backup.
"""

from collections.abc import AsyncIterator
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
  MasterDataTableSpec(name="customer_merges", file="customer_merges.json", order_by="created_at"),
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
  MasterDataTableSpec(name="invoice_attachments", file="invoice_attachments.json", order_by="created_at"),
  MasterDataTableSpec(name="invoice_underlag", file="invoice_underlag.json", order_by="created_at"),
  MasterDataTableSpec(name="peppol_deliveries", file="peppol_deliveries.json", order_by="created_at"),
  MasterDataTableSpec(name="peppol_delivery_events", file="peppol_delivery_events.json", order_by="created_at"),
  MasterDataTableSpec(name="peppol_delivery_evidence", file="peppol_delivery_evidence.json", order_by="created_at"),
  MasterDataTableSpec(name="peppol_registrations", file="peppol_registrations.json", order_by="created_at"),
  MasterDataTableSpec(name="peppol_inbound_documents", file="peppol_inbound_documents.json", order_by="received_at"),
  MasterDataTableSpec(name="digital_mailbox_dispatches", file="digital_mailbox_dispatches.json", order_by="created_at"),
  MasterDataTableSpec(name="autogiro_settings", file="autogiro_settings.json", order_by="created_at", page_key="company_id"),
  MasterDataTableSpec(name="autogiro_mandates", file="autogiro_mandates.json", order_by="created_at"),
  MasterDataTableSpec(name="autogiro_debits", file="autogiro_debits.json", order_by="debit_date"),
  MasterDataTableSpec(name="autogiro_files", file="autogiro_files.json", order_by="created_at"),
  MasterDataTableSpec(name="recurring_invoice_schedules", file="recurring_invoice_schedules.json"),
  MasterDataTableSpec(name="cash_forecast_rows", file="cash_forecast_rows.json", order_by="created_at"),
  MasterDataTableSpec(name="supplier_invoices", file="supplier_invoices.json", order_by="invoice_date"),
  MasterDataTableSpec(
    name="supplier_invoice_items",
    file="supplier_invoice_items.json",
    via=Via(parent="supplier_invoices", fk="supplier_invoice_id"),
    denormalize=Denormalize(prefix="supplier_invoice_", columns=("currency", "exchange_rate")),
  ),
  MasterDataTableSpec(name="supplier_invoice_payments", file="supplier_invoice_payments.json"),
  MasterDataTableSpec(name="supplier_invoice_attestations", file="supplier_invoice_attestations.json", order_by="decided_at"),
  MasterDataTableSpec(name="supplier_payment_batches", file="supplier_payment_batches.json", order_by="created_at"),
  MasterDataTableSpec(name="supplier_payment_batch_items", file="supplier_payment_batch_items.json", order_by="created_at"),
  MasterDataTableSpec(name="payment_orders", file="payment_orders.json", order_by="created_at"),
  MasterDataTableSpec(name="payment_order_batches", file="payment_order_batches.json", order_by="created_at"),
  MasterDataTableSpec(name="payment_order_events", file="payment_order_events.json", order_by="occurred_at"),
  MasterDataTableSpec(name="supplier_payee_confirmations", file="supplier_payee_confirmations.json", order_by="decided_at"),
  MasterDataTableSpec(
    name="invoice_inbox_items",
    file="invoice_inbox_items.json",
    order_by="created_at",
    columns=(
      "id, created_at, source, status, document_id, matched_transaction_id, created_journal_entry_id, " + "created_supplier_invoice_id, channel_context"
    ),
  ),
  MasterDataTableSpec(name="arrivals", file="arrivals.json", order_by="received_at"),
  MasterDataTableSpec(name="arrival_outputs", file="arrival_outputs.json", order_by="created_at"),
  MasterDataTableSpec(name="document_classifications", file="document_classifications.json", order_by="created_at"),
  MasterDataTableSpec(name="document_extractions", file="document_extractions.json", order_by="created_at"),
  MasterDataTableSpec(name="activities", file="activities.json", order_by="started_at"),
  MasterDataTableSpec(name="document_links", file="document_links.json", order_by="created_at"),
  MasterDataTableSpec(name="agreements", file="agreements.json", order_by="created_at"),
  MasterDataTableSpec(name="suggestion_log", file="suggestion_log.json", order_by="created_at"),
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
  MasterDataTableSpec(name="bank_transaction_parts", file="bank_transaction_parts.json", order_by="created_at"),
  MasterDataTableSpec(name="webshop_orders", file="webshop_orders.json", order_by="order_date"),
  MasterDataTableSpec(name="pos_sales_days", file="pos_sales_days.json", order_by="business_date"),
  MasterDataTableSpec(name="sales_orders", file="sales_orders.json", order_by="order_date"),
  MasterDataTableSpec(name="sales_order_items", file="sales_order_items.json", order_by="created_at"),
  MasterDataTableSpec(name="webshop_store_settings", file="webshop_store_settings.json"),
  MasterDataTableSpec(name="transaction_voucher_links", file="transaction_voucher_links.json"),
  MasterDataTableSpec(name="bank_file_imports", file="bank_file_imports.json", order_by="created_at"),
  MasterDataTableSpec(name="register_import_runs", file="register_import_runs.json", order_by="created_at"),
  MasterDataTableSpec(name="cash_accounts", file="cash_accounts.json"),
  MasterDataTableSpec(name="invoice_payee_defaults", file="invoice_payee_defaults.json"),
  MasterDataTableSpec(name="collection_connections", file="collection_connections.json", order_by="created_at"),
  MasterDataTableSpec(name="collection_connection_events", file="collection_connection_events.json", order_by="created_at"),
  MasterDataTableSpec(name="collection_cases", file="collection_cases.json", order_by="created_at"),
  MasterDataTableSpec(name="collection_case_events", file="collection_case_events.json", order_by="created_at"),
  MasterDataTableSpec(name="collection_payment_forwards", file="collection_payment_forwards.json", order_by="created_at"),
  MasterDataTableSpec(name="collection_sweep_hits", file="collection_sweep_hits.json", order_by="created_at"),
  MasterDataTableSpec(name="collection_collected_payments", file="collection_collected_payments.json", order_by="created_at"),
  MasterDataTableSpec(name="collection_settlements", file="collection_settlements.json", order_by="created_at"),
  MasterDataTableSpec(name="collection_settlement_lines", file="collection_settlement_lines.json", order_by="created_at"),
  MasterDataTableSpec(name="invoice_write_offs", file="invoice_write_offs.json", order_by="decided_at"),
  MasterDataTableSpec(name="counterparty_setoffs", file="counterparty_setoffs.json", order_by="created_at"),
  MasterDataTableSpec(name="mapping_rules", file="mapping_rules.json"),
  MasterDataTableSpec(name="categorization_templates", file="categorization_templates.json"),
  MasterDataTableSpec(name="booking_template_library", file="booking_template_library.json"),
  MasterDataTableSpec(name="skattekonto_rules", file="skattekonto_rules.json"),
  MasterDataTableSpec(name="company_grants", file="company_grants.json", order_by="created_at"),
  MasterDataTableSpec(name="company_grant_uses", file="company_grant_uses.json", order_by="created_at"),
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
  MasterDataTableSpec(name="vacation_liability_remeasurements", file="vacation_liability_remeasurements.json"),
  MasterDataTableSpec(name="salary_worked_days", file="salary_worked_days.json"),
  MasterDataTableSpec(name="salary_payslip_links", file="salary_payslip_links.json"),
  MasterDataTableSpec(name="salary_payment_files", file="salary_payment_files.json", order_by="generated_at"),
  MasterDataTableSpec(name="shift_premium_rules", file="shift_premium_rules.json"),
  MasterDataTableSpec(name="agi_declarations", file="agi_declarations.json", order_by="created_at"),
  MasterDataTableSpec(name="agi_kvittenser", file="agi_kvittenser.json", order_by="recorded_at"),
  MasterDataTableSpec(name="mileage_trips", file="mileage_trips.json", order_by="trip_date"),
  MasterDataTableSpec(name="expense_claims", file="expense_claims.json", order_by="expense_date"),
  MasterDataTableSpec(name="expense_payout_batches", file="expense_payout_batches.json", order_by="payout_date"),
  MasterDataTableSpec(name="assets", file="assets.json", order_by="created_at"),
  MasterDataTableSpec(name="depreciation_schedules", file="depreciation_schedules.json", order_by="created_at"),
  MasterDataTableSpec(name="asset_components", file="asset_components.json", order_by="created_at"),
  MasterDataTableSpec(name="depreciation_schedule_components", file="depreciation_schedule_components.json", order_by="created_at"),
  MasterDataTableSpec(name="asset_value_adjustments", file="asset_value_adjustments.json", order_by="created_at"),
  MasterDataTableSpec(name="deferred_tax_assessments", file="deferred_tax_assessments.json", order_by="created_at"),
  MasterDataTableSpec(name="deferred_tax_items", file="deferred_tax_items.json", order_by="created_at"),
  MasterDataTableSpec(name="k3_transitions", file="k3_transitions.json", order_by="created_at"),
  MasterDataTableSpec(name="asset_transition_splits", file="asset_transition_splits.json", order_by="created_at", page_key="asset_id"),
  MasterDataTableSpec(name="finance_leases", file="finance_leases.json", order_by="created_at"),
  MasterDataTableSpec(name="finance_lease_postings", file="finance_lease_postings.json", order_by="created_at"),
  MasterDataTableSpec(name="corporate_meetings", file="corporate_meetings.json", order_by="created_at"),
  MasterDataTableSpec(name="corporate_decisions", file="corporate_decisions.json", order_by="created_at"),
  MasterDataTableSpec(name="share_register_settings", file="share_register_settings.json", order_by="created_at"),
  MasterDataTableSpec(name="share_classes", file="share_classes.json", order_by="created_at"),
  MasterDataTableSpec(name="share_register_events", file="share_register_events.json", order_by="created_at"),
  MasterDataTableSpec(name="company_roles", file="company_roles.json", order_by="created_at"),
  MasterDataTableSpec(name="company_signatory_rules", file="company_signatory_rules.json", order_by="created_at"),
  MasterDataTableSpec(name="beneficial_owner_assessments", file="beneficial_owner_assessments.json", order_by="created_at"),
  MasterDataTableSpec(name="dividends", file="dividends.json", order_by="created_at"),
  MasterDataTableSpec(name="dividend_distributions", file="dividend_distributions.json", order_by="created_at"),
  MasterDataTableSpec(name="ku31_filings", file="ku31_filings.json", order_by="created_at"),
  MasterDataTableSpec(name="ku31_specification_numbers", file="ku31_specification_numbers.json", order_by="created_at"),
  MasterDataTableSpec(name="shareholder_contributions", file="shareholder_contributions.json", order_by="created_at"),
  MasterDataTableSpec(name="capital_changes", file="capital_changes.json", order_by="created_at"),
  MasterDataTableSpec(name="k10_owner_inputs", file="k10_owner_inputs.json", order_by="created_at"),
  MasterDataTableSpec(name="owner_loans", file="owner_loans.json", order_by="created_at"),
  MasterDataTableSpec(name="owner_loan_interest", file="owner_loan_interest.json", order_by="created_at"),
  MasterDataTableSpec(name="ku20_specification_numbers", file="ku20_specification_numbers.json", order_by="created_at"),
  MasterDataTableSpec(name="securities_and_contingencies", file="securities_and_contingencies.json", order_by="created_at"),
  MasterDataTableSpec(name="company_group_links", file="company_group_links.json", order_by="created_at"),
  MasterDataTableSpec(name="inventory_counts", file="inventory_counts.json", order_by="created_at"),
  MasterDataTableSpec(name="inventory_count_rows", file="inventory_count_rows.json", order_by="created_at"),
  MasterDataTableSpec(name="accrual_schedules", file="accrual_schedules.json", order_by="created_at"),
  MasterDataTableSpec(name="accrual_schedule_installments", file="accrual_schedule_installments.json", order_by="created_at"),
  MasterDataTableSpec(name="dimensions", file="dimensions.json", order_by="created_at"),
  MasterDataTableSpec(name="dimension_values", file="dimension_values.json", order_by="created_at"),
  MasterDataTableSpec(name="account_dimension_rules", file="account_dimension_rules.json"),
  MasterDataTableSpec(name="budgets", file="budgets.json", order_by="created_at"),
  MasterDataTableSpec(name="budget_lines", file="budget_lines.json", order_by="created_at"),
  MasterDataTableSpec(name="voucher_gap_explanations", file="voucher_gap_explanations.json", order_by="created_at"),
  MasterDataTableSpec(name="journal_entry_rattelse_log", file="journal_entry_rattelse_log.json", order_by="created_at"),
  MasterDataTableSpec(name="business_events", file="business_events.json", order_by="created_at"),
  MasterDataTableSpec(name="business_event_entries", file="business_event_entries.json", order_by="created_at"),
  MasterDataTableSpec(name="account_reconciliations", file="account_reconciliations.json", order_by="signed_at"),
  MasterDataTableSpec(name="vat_check_reviews", file="vat_check_reviews.json", order_by="created_at"),
  MasterDataTableSpec(name="vat_momsredovisning_marks", file="vat_momsredovisning_marks.json", order_by="created_at"),
  MasterDataTableSpec(name="account_reconciliation_settlements", file="account_reconciliation_settlements.json", order_by="settled_at"),
  MasterDataTableSpec(name="bokslut_checklist_items", file="bokslut_checklist_items.json", order_by="updated_at", page_key="item_key"),
  MasterDataTableSpec(name="contract_revenue_settings", file="contract_revenue_settings.json", order_by="created_at"),
  MasterDataTableSpec(name="contract_revenue_contracts", file="contract_revenue_contracts.json", order_by="created_at"),
  MasterDataTableSpec(name="contract_revenue_bookings", file="contract_revenue_bookings.json", order_by="created_at"),
  MasterDataTableSpec(name="journal_entry_no_doc_required", file="journal_entry_no_doc_required.json", page_key="journal_entry_id"),
  MasterDataTableSpec(name="rot_rut_payout_requests", file="rot_rut_payout_requests.json", order_by="created_at"),
  MasterDataTableSpec(
    name="rot_rut_payout_request_items", file="rot_rut_payout_request_items.json", via=Via(parent="rot_rut_payout_requests", fk="request_id")
  ),
  MasterDataTableSpec(name="fiscal_period_tax_adjustments", file="fiscal_period_tax_adjustments.json", order_by="created_at"),
  MasterDataTableSpec(name="ink3_underlag_inputs", file="ink3_underlag_inputs.json", order_by="created_at"),
  MasterDataTableSpec(name="ne_declaration_inputs", file="ne_declaration_inputs.json", order_by="created_at"),
  MasterDataTableSpec(name="tax_loss_carryforwards", file="tax_loss_carryforwards.json", order_by="created_at"),
  MasterDataTableSpec(name="tax_assessment_notices", file="tax_assessment_notices.json", order_by="created_at"),
  MasterDataTableSpec(name="arsredovisning_narratives", file="arsredovisning_narratives.json"),
  MasterDataTableSpec(name="annual_report_profiles", file="annual_report_profiles.json", order_by="created_at"),
  MasterDataTableSpec(name="fiscal_period_frameworks", file="fiscal_period_frameworks.json", order_by="created_at"),
  MasterDataTableSpec(name="annual_report_versions", file="annual_report_versions.json", order_by="created_at"),
  MasterDataTableSpec(name="annual_report_validation_runs", file="annual_report_validation_runs.json", order_by="created_at"),
  MasterDataTableSpec(name="arsredovisning_signature_requests", file="arsredovisning_signature_requests.json", order_by="created_at"),
  MasterDataTableSpec(name="signing_requests", file="signing_requests.json", order_by="created_at"),
  MasterDataTableSpec(
    name="signing_request_signers",
    file="signing_request_signers.json",
    order_by="created_at",
    columns=(
      "id, company_id, signing_request_id, position, name, email, role_label, user_id, lock_kind, "
      + "annual_report_signature_id, link_sent_at, last_reminded_at, status, signed_at, bankid_given_name, "
      + "bankid_surname, user_visible_data, declined_at, decline_reason, created_at, updated_at"
    ),
  ),
  MasterDataTableSpec(name="arsredovisning_submissions", file="arsredovisning_submissions.json"),
  MasterDataTableSpec(name="forenklat_arsbokslut_inputs", file="forenklat_arsbokslut_inputs.json", order_by="created_at"),
  MasterDataTableSpec(name="kontantmetod_cutoff_entries", file="kontantmetod_cutoff_entries.json", order_by="created_at"),
  MasterDataTableSpec(name="company_settings", file="company_settings.json"),
  MasterDataTableSpec(name="company_attest_policies", file="company_attest_policies.json", page_key="company_id"),
  MasterDataTableSpec(name="company_attest_limits", file="company_attest_limits.json", order_by="created_at"),
  MasterDataTableSpec(name="company_attest_substitutes", file="company_attest_substitutes.json", order_by="created_at"),
  MasterDataTableSpec(name="booking_review_rules", file="booking_review_rules.json", order_by="created_at"),
  MasterDataTableSpec(name="booking_review_stamps", file="booking_review_stamps.json", order_by="reviewed_at", page_key="journal_entry_id"),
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
    "company_grant_settings": "revision/behandlingshistorik.json (every pause and resumption of the rules for automatic booking, dated)",
  }
)

# Company-scoped tables deliberately kept out of the archive, with the reason: platform state, secrets, telemetry and
# re-fetchable mirrors do not belong in a portable räkenskapsinformation backup.
ARCHIVE_EXCLUDED_TABLES: Final = MappingProxyType(
  {
    "company_formations": (
      "the founder's draft before the company existed (answers, payment state); the company it set up exports its "
      + "aktiebok, roles, verifikat and the founding documents themselves"
    ),
    "ledger_account_days": ("sums of the journal per account and day, derived by triggers and rebuilt from it; the journal itself is " + "exported"),
    "vat_eu_trade_fiscal_years": (
      "which räkenskapsår the nightly pass saw EU trade in, derived from the journal exported here; it only dates the " + "helårsmoms deadline"
    ),
    "ledger_dimension_days": "the same sums per dimension value, derived from the journal lines exported here",
    "ledger_account_days_companies": "which companies the derived ledger sums are built for; no accounting content",
    "ledger_account_entries": "which verifikat have lines on which account, derived by triggers from the journal exported here",
    "ledger_dimension_entries": "the same per dimension value, derived from the journal lines exported here",
    "ledger_tagset_days": (
      "the same sums per account, day and the lines' whole dimension tag set, derived by triggers from the journal " + "lines exported here"
    ),
    "ledger_tagset_days_companies": "which companies the tag set sums are built for; no accounting content",
    "bokio_supplier_completion_work": "opt-in provider recovery scheduling and leases; no accounting content",
    "bokio_supplier_completion_entries": "retry receipts; completed invoices, source identities and processing history are exported separately",
    "invoice_completion_work": "provider scan cursors and scheduling leases; no accounting content",
    "invoice_completion_entries": ("re-fetchable matching evidence and retry receipts; completed invoices and processing history are exported " + "separately"),
    "sie_period_read_leases": "short-lived coordination leases; no accounting content",
    "fortnox_terms_backfill_progress": (
      "one-off backfill cursor and the ids of customer and supplier cards it changed; the cards themselves are " + "exported"
    ),
    "register_repair_progress": "one-off repair cursor and what it changed on customer and supplier cards; the cards themselves are exported",
    "peppol_access": "platform access grant (status, sending cap); no bookkeeping content",
    "peppol_alerts": (
      "which Peppol problems the health check already mailed about (dedupe claims); the deliveries and inbound " + "documents themselves are exported"
    ),
    "agent_conversations": "AI assistant state, not räkenskapsinformation",
    "agent_memory": "AI assistant state, not räkenskapsinformation",
    "agent_profiles": "AI assistant state, not räkenskapsinformation",
    "company_skills": "Company/team AI instructions; proposal provenance is retained in pending_operations and audit_log",
    "company_agent_knowledge": "which knowledge packs each AI agent carries for the company; configuration, not räkenskapsinformation",
    "community_feedback": "upvotes on shared community agent instructions; not räkenskapsinformation",
    "api_keys": "secrets",
    "api_key_companies": "per-key company allowlist (API access control), not räkenskapsinformation",
    "permission_shadow_log": (
      "where a permission check run in shadow mode disagreed with the live one (ids and codes, kept 7 days); " + "diagnostics, not räkenskapsinformation"
    ),
    "service_accounts": (
      "non-human principals and their sponsors (API access control), not räkenskapsinformation; their creation and "
      + "revocation are in audit_log and every write names the account by label"
    ),
    "bank_connect_invites": "signatory link tokens (secrets, hashed) for a bank consent; expire in 7 days, not räkenskapsinformation",
    "supplier_invoice_attest_links": (
      "attest mail link tokens (secrets, hashed) for one attester and one invoice; expire in 7 days, not "
      + "räkenskapsinformation (every decision made through them is exported in supplier_invoice_attestations)"
    ),
    "supplier_invoice_attest_batches": (
      "batched attest mail link tokens (secrets, hashed) for one attester and the invoices one mail listed; expire in "
      + "7 days, not räkenskapsinformation (every decision made through them is exported in "
      + "supplier_invoice_attestations)"
    ),
    "supplier_invoice_attest_mail_state": (
      "which attest mails (request, reminders, notices) have gone out for an invoice, so each goes once; mail "
      + "bookkeeping, not räkenskapsinformation (the decisions are exported in supplier_invoice_attestations)"
    ),
    "party_person_private": (
      "the personnummer (ciphertext and keyed HMAC) and postal address of the people in the aktiebok and the roles; "
      + "personal data, never exported as a table (an owner or admin prints them in the aktiebok PDF)"
    ),
    "party_person_private_history": (
      "the identity number (ciphertext) and postal address a holder in the aktiebok had before a change, kept ten "
      + "years (ABL 5:3); personal data, never exported as a table"
    ),
    "signing_signer_private": (
      "per signer the personnummer lock (hash and ciphertext) and the BankID signature with the full personnummer; "
      + "operational personal data, never exported as a table (the signatures are in each completed request's evidence "
      + "package, an archive document)"
    ),
    "payment_signing_links": (
      "signing link tokens (secrets, hashed) for a basket of bank payments; expire in 72 hours, not "
      + "räkenskapsinformation (the payment orders and their events, who approved and who signed, are exported)"
    ),
    "bank_connections": "PSD2 connection state and tokens, not portable",
    "bank_connection_psus": (
      "the personnummer (encrypted) a bank consent was created with, kept only to send it again on later calls to "
      + "that consent; operational personal data, never exported, not räkenskapsinformation"
    ),
    "payment_batch_psus": (
      "the personnummer (encrypted) a signing's bank payments were created with, and the IP address the signing was "
      + "started from (cleared once none of its payments is at the bank), kept only to send them again on their status "
      + "reads and cancels; operational personal data, never exported, not räkenskapsinformation (the payment orders "
      + "and their events are exported)"
    ),
    "company_payment_verifications": (
      "the payment provider's KYC status of the company as last read plus a 24-hour form link (sensitive); "
      + "re-readable from the provider, not räkenskapsinformation"
    ),
    "company_bank_payment_allowances": (
      "platform configuration: how many bank payments a month the company may send through the payment provider; not "
      + "räkenskapsinformation (the payment orders and their events are exported)"
    ),
    "bank_payment_allowance_requests": "support requests for more included bank payments a month; platform correspondence, not räkenskapsinformation",
    "bolagsverket_avtal_acceptances": "service agreement acceptance state",
    "bolagsverket_subscriptions": "integration subscription state",
    "booking_template_hidden": "per-company UI preference (hidden system templates); no bookkeeping content",
    "booking_template_usage": "usage telemetry",
    "calendar_feeds": "feed tokens (secrets)",
    "capability_grants": "entitlement state",
    "categorize_calibration_samples": (
      "anonymous auto-booking confidence telemetry; no company_id since 20260922173222, so nothing company-scoped to " + "archive"
    ),
    "transaction_assistant_reads": "the assistant's proposal for an unbooked transaction, recomputed on demand; no bookkeeping content",
    "chat_messages": "AI assistant state, not räkenskapsinformation",
    "chat_sessions": "AI assistant state, not räkenskapsinformation",
    "company_capability_config": "entitlement state",
    "legal_acceptances": (
      "which person accepted which version of Accounted's terms and DPA, the provider relationship rather than "
      + "räkenskapsinformation; company_id is context only"
    ),
    "company_suggestions": (
      "which suggestions are open, snoozed or declined; the proposals and decisions are pending_operations rows and " + "every package switch an audit_log row"
    ),
    "company_questions": (
      "questions put to the company and how each ended; an answer worth keeping is saved as an agent_memory fact. AI "
      + "assistant state, not räkenskapsinformation"
    ),
    "company_question_operations": (
      "which staged operations were linked to which question; the operations themselves are pending_operations rows. "
      + "AI assistant state, not räkenskapsinformation"
    ),
    "byra_task_rules": (
      "a byrå team's recurring tasks for the client (title, schedule, owner, note): the firm's own planning of its "
      + "work, not the company's räkenskapsinformation and not the client's to export"
    ),
    "byra_task_completions": "who in the byrå team ticked which recurring task done, and when: the firm's own work log, as byra_task_rules",
    "company_inbound_domains": "inbound-mail infrastructure",
    "company_inboxes": "inbound-mail infrastructure",
    "company_sending_domains": "outbound-mail infrastructure (sender domain verification state)",
    "company_invitations": "membership state, meaningless outside the platform",
    "company_members": "membership state, meaningless outside the platform",
    "rattelse_actor_names": (
      "the name behind a platform user id, kept for the reports' labels after the account is deleted; user identities "
      + "are platform state, like company_members"
    ),
    "company_subscriptions": "billing state",
    "usage_statements": (
      "billing state: Accounted's monthly usage statements and invoice ids, not räkenskapsinformation (the usage "
      + "itself is in the exported payment orders, deliveries and signings)"
    ),
    "usage_consents": (
      "billing state: the charge for use above what the plan includes, opened for the company, by whom and at what " + "price; not räkenskapsinformation"
    ),
    "usage_requests": ("support requests for more of a priced service than the month includes; platform correspondence, not " + "räkenskapsinformation"),
    "deadlines": "regenerable operational calendar state",
    "dimension_retag_log": "operation log",
    "document_pages": "page text derived from the originals in dokument/; re-readable",
    "document_jobs": "pipeline queue state (read, classify and extract jobs); no bookkeeping content",
    "arkiv_findings": "nightly lint findings, recomputed from the archive and the settings; no bookkeeping content",
    "arkiv_autonomy": "audit tallies per document type, recomputed nightly from activities",
    "arkiv_graph_snapshots": (
      "the last build of the company graph, recomputed from the ledger, the agreements, the documents and the facts; " + "no content of its own"
    ),
    "arkiv_usage_daily": "daily counts of what the pipeline read and answered for the company; operational, not räkenskapsinformation",
    "ai_usage_events": "token counts per model call, kept internally to see what AI costs; operational, not räkenskapsinformation",
    "document_integrity_checks": (
      "WORM verification log (SHA-256 recompute outcomes); failures reach the archive via audit_log in " + "revision/behandlingshistorik.json"
    ),
    "email_change_requests": ("per-user in-flight login-email change claim (migration 20260903083000); gates token re-issue, not " + "räkenskapsinformation"),
    "event_log": "event bus log (the GET /api/events feed and agent telemetry), not räkenskapsinformation",
    "agent_telemetry_daily": ("anonymous daily counts of agent telemetry across all companies; no company_id, so nothing company-scoped to " + "archive"),
    "agent_tool_transitions_daily": (
      "anonymous daily counts of which MCP tool followed which across all companies; no company_id, so nothing " + "company-scoped to archive"
    ),
    "agent_telemetry_rollup_days": "which days the agent telemetry rollup has counted; platform bookkeeping, no company data",
    "event_outbox": ("event delivery queue (raw internal event payloads; event_deliveries has no company_id), not " + "räkenskapsinformation"),
    "extension_data": "extension runtime state (includes this backup's own state)",
    "idempotency_keys": "infrastructure",
    "sandbox_seed_attempts": "infrastructure: disposable demo seed coordination, no accounting records",
    "inbox_rate_counters": "infrastructure",
    "mail_connections": "mailbox OAuth grants (live refresh tokens), not portable. The receipts they find are archived as documents.",
    "digital_mailbox_connections": (
      "Kivra and Billo connection state (provider keys, sync cursor, sender switch); the documents read from the " + "mailbox are archived as arrivals"
    ),
    "migration_jobs": "provider worker leases and cursors tied to nonportable provider consents",
    "migration_job_chunks": "encrypted provider replay snapshots and worker receipts; imported documents are archived in their registers",
    "mcp_tasks": "MCP task handles: transient tool-call state with a 1-hour TTL",
    "notice_dismissals": "per-user UI notice dismissal state, not räkenskapsinformation",
    "company_portals": (
      "links to the pages where suppliers keep their invoices (Inkorg navigation, never credentials); the invoices "
      + "fetched from them are archived as documents"
    ),
    "oauth_flows": (
      "in-flight browser OAuth flow state (migration 20260907120000): state, origin, encrypted PKCE verifier and "
      + "handoff; consumed by the callback, not räkenskapsinformation"
    ),
    "notification_log": "notification dedup log",
    "bank_switch_notifications": "send log of the bank switch campaign mails (announcement, reminders, byrå nudge), not räkenskapsinformation",
    "operations": "staged-operation workflow state",
    "payment_match_log": "derived matching log",
    "pending_operations": "staged-operation workflow state",
    "pending_operation_sequences": (
      "the last proposal number handed out per company (a counter); each proposal carries its own number in " + "pending_operations.operation_number"
    ),
    "collection_batch_removals": (
      "staged-operation workflow state: items taken out of a pending collections batch; each removal is in audit_log, "
      + "and what was sent is in collection_cases"
    ),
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
    "whatsapp_conversations": ("WhatsApp bot conversation state (company_id is only a which-company pin); receipts live in " + "document_attachments"),
    "webhooks": "automation config with signing secrets",
    "woocommerce_connections": "WooCommerce connection state (encrypted API secrets)",
    "shopify_connections": "Shopify connection state (encrypted API secrets)",
    "zettle_connections": "Zettle connection state (encrypted OAuth refresh token)",
    "pos_connections": "POS connection state (venue, fetch schedule, account mapping); the days and their vouchers are dumped",
  }
)


type ArchiveScope = Literal["period", "all"]

ARCHIVE_OVERHEAD_BYTES: Final = 8 * 1024 * 1024
"""What an archive holds besides its documents (owner-value stub, RULINGS 1): the SIE file and the reports."""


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


def stream_full_archive(company_id: UUID, *, scope: ArchiveScope, period_id: UUID | None = None, include_documents: bool = True) -> AsyncIterator[bytes]:
  """The same zip streamed as it is written (src/lib/reports/full-archive-export.ts:streamFullArchive), for the
  downloads that can run for minutes (GET /account/deleted-companies/{id}/archive, auth.api.04). It reads through a
  session of its own (Accounted's service client): the stream outlives the request's session, which commits and
  closes before the response body is sent."""
  raise PortStub("src/lib/reports/full-archive-export.ts:streamFullArchive")


def stream_base_data_archive(company_id: UUID, *, include_documents: bool = True) -> AsyncIterator[bytes]:
  """The cloud backup's Grunddata.zip as it is written (src/lib/reports/full-archive-export.ts:streamBaseDataArchive): the
  registers, the SIE originals, the documents linked to no entry and the whole audit trail. It reads through a session of
  its own, as stream_full_archive does."""
  raise PortStub("src/lib/reports/full-archive-export.ts:streamBaseDataArchive")
