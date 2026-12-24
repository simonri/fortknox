"""Archive a self-billing invoice's document as its underlag: port of src/lib/supplier-invoices/self-billing/archive.ts
(ported early by purchasing.delta.10)."""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message
from api.bookkeeping import document_service
from api.bookkeeping.service import link_basis_columns
from api.bookkeeping.supplier_invoice_underlag import anchor_supplier_invoice_document
from api.logging import Logger
from api.supplier_invoices.rows import update_rows
from api.supplier_invoices.self_billing.branding import load_self_billing_branding
from api.supplier_invoices.self_billing.render import render_self_billing_pdf, self_billing_pdf_filename
from api.supplier_invoices.self_billing.snapshot import SelfBillingSnapshot

# The warning a registration carries when its document could not be archived.
SELF_BILL_DOCUMENT_ARCHIVE_FAILED_WARNING = {
  "code": "SELF_BILL_DOCUMENT_ARCHIVE_FAILED",
  "message_sv": ("Självfakturan registrerades, men dokumentet kunde inte arkiveras. Ladda ner det från fakturan och kontakta supporten om felet kvarstår."),
  "message_en": (
    "The self-billing invoice was registered, but its document could not be archived. Download it from the invoice and contact support if this persists."
  ),
}


async def archive_self_billing_document(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  log: Logger,
  *,
  supplier_invoice_id: str,
  invoice: Mapping[str, Any],
  items: Sequence[Mapping[str, Any]],
  snapshot: SelfBillingSnapshot,
  journal_entry_id: str | None,
) -> str | None:
  """Make the self-billing invoice's document and archive it as its underlag (BFL 5 kap 6-7 §, 7 kap): stored in the WORM
  archive, pointed at by supplier_invoices.document_id and linked to the verifikat when one is posted. Without a verifikat
  yet (kontantmetoden, deferred booking) the payment paths anchor it later (anchor_supplier_invoice_document).

  Runs after the registration is posted, so it never raises, and a failed step leaves nothing of itself behind: the
  document id, or None when the archive failed and the caller warns."""
  company = str(company_id)
  try:
    async with session.begin_nested():
      settings = (
        (
          await session.execute(
            text("SELECT invoice_primary_color, invoice_accent_color, logo_url, invoice_show_logo FROM company_settings WHERE company_id = CAST(:c AS uuid)"),
            {"c": company},
          )
        )
        .mappings()
        .one_or_none()
      )
      buffer = await render_self_billing_pdf(invoice=invoice, items=items, snapshot=snapshot, branding=await load_self_billing_branding(settings))
      name = self_billing_pdf_filename(
        number=invoice["supplier_invoice_number"], is_credit_note=invoice["is_credit_note"], seller_name=snapshot["seller"]["name"]
      )
      # The document the verifikat was booked from: the app made both.
      link = {"journal_entry_id": journal_entry_id, "linkBasis": link_basis_columns("system_derived")} if journal_entry_id else {}
      document = await document_service.upload_document(
        session,
        user_id,
        company_id,
        {"name": name, "buffer": buffer, "type": "application/pdf"},
        {"upload_source": "system", **link, "extractionOwner": "none"},
      )
    document_id = str(document["id"])

    linked = await update_rows(
      session,
      "supplier_invoices",
      {"document_id": document_id},
      "id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND document_id IS NULL",
      {"id": supplier_invoice_id, "c": company},
    )
    if linked.error is not None:
      log.error(
        "self-billing document archived but not linked to the invoice",
        error=db_message(linked.error),
        supplierInvoiceId=supplier_invoice_id,
        documentId=document_id,
      )
      return None
    if not journal_entry_id:
      await anchor_supplier_invoice_document(session, company_id, supplier_invoice_id)
    return document_id
  except Exception as err:
    log.error("self-billing document could not be archived", error=str(err), supplierInvoiceId=supplier_invoice_id)  # noqa: TRY400 -- the TS logged the error object
    return None
