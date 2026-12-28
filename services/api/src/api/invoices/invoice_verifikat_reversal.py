"""A storno of a customer invoice's verifikat (source_type invoice_created), refused once the invoice is sent, paid,
credited or written off (src/lib/invoices/invoice-verifikat-reversal.ts).

reverse_entry (api.bookkeeping.engine) runs the check through the reversal hook list
(api.common.composition.reversal_hooks) before anything is written. A sent or paid invoice is withdrawn with Kreditera:
the credit note reverses the sale and the invoice follows it. A storno of the verifikat alone would leave the invoice sent
or paid in the kundreskontra against a sale the ledger no longer holds.

A credited invoice, or one written off as a kundförlust, has its sale taken out of the ledger already, by the credit note's
verifikat or the kundförlust verifikat: a storno of its own verifikat would take the sale out a second time. What undoes it
is Ångra kreditering on the invoice (api.invoices.uncredit_invoice) or the storno of the kundförlust verifikat
(api.invoices.customer_loss_reversal); neither reverses this verifikat.

The invoice is the one whose journal_entry_id names the verifikat, never the one its source_id names: a verifikat that was
posted and never linked (Bokför losing its link race) books no invoice and reverses freely.

Kept free of engine imports so the engine can reach it through the composition seam without a cycle.
"""

from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.bookkeeping.service import IssuedInvoiceStornoError, WithdrawnInvoiceStornoError
from api.invoices.matchable_statuses import OWED_INVOICE_STATUSES

# Sent (overdue and part-paid included, the statuses still owed) or paid.
_SENT_OR_PAID_STATUSES: Final = (*OWED_INVOICE_STATUSES, "paid")
# The sale is out of the ledger already: by a credit note, or by a kundförlust.
_WITHDRAWN_STATUSES: Final = ("credited", "written_off")


async def assert_invoice_verifikat_reversible(session: AsyncSession, company_id: Any, journal_entry_id: Any) -> None:
  """Raises IssuedInvoiceStornoError when the invoice the verifikat books is sent or paid, and WithdrawnInvoiceStornoError
  when it is credited or written off. A failed read raises too: unknown is never reversible."""
  try:
    async with session.begin_nested():
      invoices = (
        await session.execute(
          text("SELECT id, status FROM invoices WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:je AS uuid)"),
          {"c": str(company_id), "je": str(journal_entry_id)},
        )
      ).all()
  except DBAPIError as error:
    raise RuntimeError(f"customer invoice verifikat: lookup by voucher failed: {pg_error_message(error)}") from error
  for invoice in invoices:
    if invoice.status in _SENT_OR_PAID_STATUSES:
      raise IssuedInvoiceStornoError(str(invoice.id))
  for invoice in invoices:
    if invoice.status in _WITHDRAWN_STATUSES:
      raise WithdrawnInvoiceStornoError(str(invoice.id), invoice.status)
