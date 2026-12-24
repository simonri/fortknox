"""src/lib/invoices/invoice-settlement-side.ts, the decision (ported early by invoicing.delta.09): which line of a posted
verifikat settles a customer invoice.

  bank_debit  the debit where the money landed: a kontantmetod company's invoice with no booking verifikat, where
              Dr 19xx / Cr 30xx + 26xx IS the whole booking.
  ar_credit   the 151x credit. Every other invoice: faktureringsmetoden, an invoice booked at issue before a switch to
              kontantmetoden, and a kontantmetod invoice carried over the year end (årsomföring, #3440), whose
              receivable sits on 1510.

The rest of the module (settlesOnAccount, voucherBooksSale, resolveInvoiceSettlementSide and their reads) is
invoicing.api.24's.
"""

from dataclasses import dataclass
from typing import Any, Final, Literal

type InvoiceSettlementSideName = Literal["bank_debit", "ar_credit"]


@dataclass(frozen=True, slots=True)
class InvoiceSettlementSide:
  side: InvoiceSettlementSideName
  account_prefix: str
  """BAS account prefix of the settlement line: '19' or '151'."""
  entry_side: Literal["debit", "credit"]
  """Which ledger column carries the settlement amount."""


AR_CREDIT_SIDE: Final = InvoiceSettlementSide(side="ar_credit", account_prefix="151", entry_side="credit")
BANK_DEBIT_SIDE: Final = InvoiceSettlementSide(side="bank_debit", account_prefix="19", entry_side="debit")


def invoice_settlement_side_for(accounting_method: str | None, journal_entry_id: Any) -> InvoiceSettlementSide:
  """invoiceSettlementSideFor: the twin of the SQL invoice_settlement_side(). A missing method is faktureringsmetoden, as in
  the SQL COALESCE."""
  return BANK_DEBIT_SIDE if accounting_method == "cash" and not journal_entry_id else AR_CREDIT_SIDE
