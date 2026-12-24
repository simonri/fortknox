"""Which line of a posted verifikat settles a customer invoice: src/lib/invoices/invoice-settlement-side.ts
resolveInvoiceSettlementSide and the `invoice_settlement_side(p_invoice_id, p_company_id)` SQL function (20261018131110).

Ported early by banking.delta.14 for link_transaction_to_journal_entry; invoicing.api.24 owns the module and brings the
rest of it (settlesOnAccount, voucherBooksSale, voucherReversesSale, vouchersBookingSale) with the voucher matcher.

  bank_debit  the 19xx debit where the money landed: a kontantmetod company's invoice with no booking verifikat
              (journal_entry_id IS NULL), whose payment voucher is the whole booking.
  ar_credit   the 151x credit: every other invoice, a kontantmetod invoice carried over the year end included (#3440),
              whose receivable sits on 1510.

The invoice row is read here from its id, on purpose: a caller's narrow projection must not be able to flip the side.
"""

from dataclasses import dataclass
from typing import Any, Literal

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message

log = structlog.get_logger("invoice-settlement-side")


@dataclass(frozen=True, slots=True)
class InvoiceSettlementSide:
  side: Literal["bank_debit", "ar_credit"]
  # BAS account prefix of the settlement line.
  account_prefix: str
  # Which ledger column carries the settlement amount.
  entry_side: Literal["debit", "credit"]


AR_CREDIT_SIDE = InvoiceSettlementSide("ar_credit", "151", "credit")
BANK_DEBIT_SIDE = InvoiceSettlementSide("bank_debit", "19", "debit")


async def resolve_invoice_settlement_side(session: AsyncSession, company_id: Any, invoice_id: Any) -> InvoiceSettlementSide:
  """The side that settles the invoice. A failed read, or an invoice the company does not have, answers the 151x credit:
  the side a cash voucher that books revenue and moms can never pass as."""
  try:
    async with session.begin_nested():
      cash_unbooked = await session.scalar(
        text("""
          SELECT COALESCE(cs.accounting_method, 'accrual') = 'cash' AND i.journal_entry_id IS NULL
          FROM invoices i LEFT JOIN company_settings cs ON cs.company_id = i.company_id
          WHERE i.id = CAST(:i AS uuid) AND i.company_id = CAST(:c AS uuid)
        """),
        {"i": str(invoice_id), "c": str(company_id)},
      )
  except DBAPIError as err:
    log.warning("settlement side read failed; using the 151x credit", companyId=str(company_id), invoiceId=str(invoice_id), message=pg_error_message(err))
    return AR_CREDIT_SIDE
  return BANK_DEBIT_SIDE if cash_unbooked else AR_CREDIT_SIDE
