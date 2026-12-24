"""The supplier invoice side of a storno of its registration verifikat (source_type supplier_invoice_registered). Port of
src/lib/supplier-invoices/registration-reversal.ts.

reverse_entry runs both functions through the reversal hook list (api.common.composition.reversal_hooks). The invoice is
the one whose registration_journal_entry_id names the verifikat, never the one its source_id names: a registration that
was posted and never linked (the create flow undoing a failed registration, Bokför losing its link race) registers no
invoice and reverses freely.

Before the storno: refused while the invoice is credited. Its credit note's verifikat took the purchase out of the ledger
already, so a storno of the registration would take it out a second time. The credit is undone first with Ångra
kreditering, which reverses the credit note's own verifikat (supplier_credit_note), never this one. A credit note row
rests at 'credited' too and can name a verifikat of its own; it is not the invoice this check is about. Then refused while
the invoice has payments (a payment row, or a paid amount). They clear 2440 against the registration, so they are undone
first.

After the storno: the pointer is cleared. That is the state of an invoice registered without its verifikat
(defer_invoice_booking, #967), and the state delete_last_voucher leaves when it deletes a registration verifikat: the
invoice reads not booked and the Bokför step (book_service.py) books it again. Its status is left as it is.
"""

from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping.service import SupplierInvoiceRegistrationCreditedError, SupplierInvoiceRegistrationHasPaymentsError

log = structlog.get_logger("supplier-invoices/registration-reversal")


async def assert_supplier_invoice_registration_reversible(session: AsyncSession, company_id: UUID | str, journal_entry_id: str) -> None:
  """Raises SupplierInvoiceRegistrationCreditedError when the invoice the verifikat registers is credited, and
  SupplierInvoiceRegistrationHasPaymentsError when it has payments."""
  params: dict[str, Any] = {"c": str(company_id), "je": str(journal_entry_id)}
  found = await attempt(
    session,
    """
      SELECT id::text AS id, paid_amount, status, is_credit_note FROM supplier_invoices
       WHERE company_id = CAST(:c AS uuid) AND registration_journal_entry_id = CAST(:je AS uuid)
    """,
    params,
  )
  if found.error is not None:
    raise RuntimeError(f"supplier invoice registration: lookup by voucher failed: {db_message(found.error)}")
  invoices = found.rows
  if not invoices:
    return

  credited = next((i for i in invoices if i["status"] == "credited" and i["is_credit_note"] is not True), None)
  if credited is not None:
    raise SupplierInvoiceRegistrationCreditedError(credited["id"])

  paid = next((i for i in invoices if (i["paid_amount"] or 0) > 0), None)
  if paid is not None:
    raise SupplierInvoiceRegistrationHasPaymentsError(paid["id"])

  payments = await attempt(
    session,
    """
      SELECT supplier_invoice_id::text AS supplier_invoice_id FROM supplier_invoice_payments
       WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = ANY(CAST(:ids AS uuid[])) LIMIT 1
    """,
    {"c": str(company_id), "ids": [i["id"] for i in invoices]},
  )
  if payments.error is not None:
    raise RuntimeError(f"supplier invoice registration: payment lookup failed: {db_message(payments.error)}")
  if payments.first is not None:
    raise SupplierInvoiceRegistrationHasPaymentsError(payments.first["supplier_invoice_id"])


async def release_supplier_invoice_registration_after_reversal(session: AsyncSession, company_id: UUID | str, journal_entry_id: str) -> None:
  """Clears the registration pointer that names the reversed verifikat, so the invoice reads not booked."""
  released = await attempt(
    session,
    """
      UPDATE supplier_invoices SET registration_journal_entry_id = NULL
       WHERE company_id = CAST(:c AS uuid) AND registration_journal_entry_id = CAST(:je AS uuid)
    """,
    {"c": str(company_id), "je": str(journal_entry_id)},
  )
  if released.error is not None:
    # The storno stands (BFL); the invoice still reads booked against it until the pointer is cleared by hand.
    log.error(
      "supplier invoice registration not released after a storno",
      error=db_message(released.error),
      companyId=str(company_id),
      journalEntryId=str(journal_entry_id),
    )
