"""src/lib/invoices/supplier-voucher-matching.ts (invoicing.api.13): link an existing posted verifikat to a supplier
invoice as its payment row.

Stubs (PLAN 4.10) until invoicing.api.13 ports the file: invoicing.api.04's bulk reconcile reaches the matcher and the
link through these two names (row: docs/port/manifest/stubs/invoicing.csv). The candidate shape is the TS's
SupplierVoucherCandidate.
"""

from typing import Any, Literal, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.invoices.voucher_matching import LinkOutcome


class SupplierVoucherCandidate(TypedDict):
  journal_entry_id: str
  voucher_series: str | None
  voucher_number: int | None
  entry_date: str
  description: str
  ap_debit_amount: Any
  """What this voucher can settle, always positive, in the INVOICE's currency (never the raw SEK ledger column)."""
  settlement_side: Literal["ap_debit", "bank_credit"]
  currency: str
  ap_line_currency: str | None
  period_locked: bool
  confidence: float
  match_reason: str


async def find_matching_vouchers_for_supplier_invoice(
  session: AsyncSession, company_id: Any, invoice: dict[str, Any], *, limit: int = 10, date_window_days: int | None = None
) -> list[SupplierVoucherCandidate]:
  """findMatchingVouchersForSupplierInvoice: posted vouchers carrying the invoice's settlement side, best first."""
  raise PortStub("src/lib/invoices/supplier-voucher-matching.ts:findMatchingVouchersForSupplierInvoice")


async def link_supplier_invoice_to_voucher(
  session: AsyncSession, user_id: Any, company_id: Any, *, supplier_invoice_id: str, journal_entry_id: str, notes: str | None = None
) -> LinkOutcome:
  """linkSupplierInvoiceToVoucher: the atomic link (RPC link_supplier_invoice_to_voucher) plus its follow-ups.
  `result` carries paymentId, invoiceStatus, paidAmount, remainingAmount, paymentAmount, journalEntryId and
  reconciledTransactionId; a refusal carries `code`."""
  raise PortStub("src/lib/invoices/supplier-voucher-matching.ts:linkSupplierInvoiceToVoucher")
