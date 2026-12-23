"""What happened, in business terms: the closed list of business event kinds (port of src/lib/posting/kinds.ts).

Derived from journal_entries.source_type, so every verifikat the engine can post has a kind, and the read-side projection
answers the same vocabulary for history; a few acts booked under a generic source type are named only by their producer
(KINDS_WITHOUT_SOURCE_TYPE). Several source types can be one business act (an invoice paid by bank or in cash is one
payment received). Sweden-only acts carry the se. prefix.

Closed and add-only: a kind is never renamed or removed, because events are kept seven years (BFL 7 kap.). The database
checks the shape only (business_events_kind_check), so adding one needs no migration.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from api.common.zod import compile_js_regex

BUSINESS_EVENT_KINDS: tuple[str, ...] = (
  "ledger.manual",
  "ledger.storno",
  "ledger.correction",
  "ledger.opening_balance",
  "ledger.history_import",
  "ledger.system",
  "ledger.accrual",
  "ledger.currency_revaluation",
  "bank.categorized",
  "sale.invoiced",
  "sale.payment_received",
  "sale.credited",
  "sale.reminder_fee",
  "sale.webshop_order",
  "sale.pos_daily_takings",
  "sale.payout_settled",
  "purchase.registered",
  "purchase.paid",
  "purchase.credited",
  "purchase.document_booked",
  "payroll.salary_paid",
  "expense.claimed",
  "expense.paid_out",
  "vat.settled",
  "year_end.closing",
  "year_end.result_appropriated",
  "se.rot_rut.payout_received",
  "se.rot_rut.reclaimed",
  "se.rot_rut.reclassified",
  "expense.mileage_allowance",
  "asset.depreciated",
  "asset.disposed",
  "se.tax_account.booked",
  "payroll.vacation_liability_adjusted",
  "sale.customer_loss",
  "counterparty.set_off",
  "asset.impaired",
  "asset.impairment_reversed",
  "ledger.k3_transition",
)

KINDS_WITHOUT_SOURCE_TYPE: tuple[str, ...] = (
  "expense.mileage_allowance",
  "asset.depreciated",
  "asset.disposed",
  "payroll.vacation_liability_adjusted",
  "asset.impaired",
  "asset.impairment_reversed",
  "ledger.k3_transition",
)
"""The kinds no source type maps to: business acts whose verifikat carries a generic source type, so only the producer that
records the event can name them. Milersättning is booked with source_type 'manual' (its history projects as
ledger.manual), a planenlig avskrivning as 'year_end', an asset disposal, nedskrivning (and its reversal) and the
transition to K3 as 'system', and the semesterårsavslut's adjustment of the semesterlöneskuld as 'salary_payment' although
no salary is paid."""

BUSINESS_EVENT_KIND_PATTERN = compile_js_regex(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
"""The shape business_events_kind_check enforces."""

KIND_BY_SOURCE_TYPE: Mapping[str, str] = MappingProxyType(
  {
    "manual": "ledger.manual",
    "storno": "ledger.storno",
    "correction": "ledger.correction",
    "opening_balance": "ledger.opening_balance",
    "import": "ledger.history_import",
    "system": "ledger.system",
    "tax_account": "se.tax_account.booked",
    "accrual": "ledger.accrual",
    "currency_revaluation": "ledger.currency_revaluation",
    "bank_transaction": "bank.categorized",
    "invoice_created": "sale.invoiced",
    "invoice_paid": "sale.payment_received",
    "invoice_cash_payment": "sale.payment_received",
    "credit_note": "sale.credited",
    "reminder_fee": "sale.reminder_fee",
    "webshop_order": "sale.webshop_order",
    "pos_daily_sales": "sale.pos_daily_takings",
    "stripe_payout": "sale.payout_settled",
    "supplier_invoice_registered": "purchase.registered",
    "supplier_invoice_paid": "purchase.paid",
    "supplier_invoice_cash_payment": "purchase.paid",
    "supplier_invoice_privately_paid": "purchase.paid",
    "supplier_credit_note": "purchase.credited",
    "inbox_item": "purchase.document_booked",
    "salary_payment": "payroll.salary_paid",
    "expense_claim": "expense.claimed",
    "expense_payout": "expense.paid_out",
    "vat_settlement": "vat.settled",
    "year_end": "year_end.closing",
    "result_appropriation": "year_end.result_appropriated",
    "rot_rut_payout": "se.rot_rut.payout_received",
    "rot_rut_reclaim": "se.rot_rut.reclaimed",
    "rot_rut_reclassification": "se.rot_rut.reclassified",
    "collection_settlement": "sale.payout_settled",
    "customer_loss": "sale.customer_loss",
    "counterparty_setoff": "counterparty.set_off",
  }
)
"""The kind of every source type."""


def is_business_event_kind(value: Any) -> bool:
  return isinstance(value, str) and value in BUSINESS_EVENT_KINDS


def kind_for_source_type(source_type: str | None) -> str | None:
  """The kind a source type maps to, or None for a value outside the list."""
  return KIND_BY_SOURCE_TYPE.get(source_type) if source_type else None
