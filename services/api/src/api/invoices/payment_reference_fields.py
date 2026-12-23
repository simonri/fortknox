"""src/lib/invoices/payment-reference-fields.ts (ported early by invoicing.delta.03): the payment reference of a customer
invoice as a field of every read outside the app (crm#1886): the v1 invoice responses, the MCP invoice reads and the
`invoice.sent` event.

  payment_reference       what the payer writes with the payment
  payment_reference_type  'ocr' or 'invoice_number'

Both are None on a document that asks nobody to pay under a reference: one without a number yet (a draft), a credit note,
a quote, a proforma, a delivery note, and an invoice Bankgirot debits by Autogiro.

Nothing is derived here. Which reference an invoice carries is invoice_payment_reference (payment_rows.py), the function
the PDF payment box, the mails and the bank-app QR read, with the same inputs the PDF render gives it: the company with the
invoice's payee applied and the customer's language. So the field follows the company's settings as the PDF does.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.zod import js_trim
from api.invoices.payment_accounts import company_with_invoice_payment_account, invoice_requires_payment_account
from api.invoices.payment_rows import invoice_autogiro_payer_number, invoice_payment_reference
from api.invoices.rows import select_one
from api.money import to_double

# The two fields in words, for the endpoint documentation of every door that returns them (the OpenAPI spec and the
# generated API skill read it).
PAYMENT_REFERENCE_PITFALL: Final = (
  "payment_reference is the reference the invoice asks the payer to quote, the one its PDF prints; payment_reference_type says how it is built. "
  + "ocr: the digits of invoice_number followed by a Luhn (10-modulen) check digit, 2 to 25 digits (invoice 2026-0042 gives 202600425). "
  + "When the company setting invoice_ocr_length_digit is true, Bankgirot's length digit stands before the check digit (202600425 becomes 2026004206), "
  + "for a bankgiro whose OCR control also checks the length; without it the reference fits a control of the check digit alone. "
  + "invoice_number: the invoice number as it is, written as the message of the payment. "
  + "An invoice carries ocr when it is printed in Swedish with a bankgiro or plusgiro and the company has not turned the OCR reference off, "
  + "otherwise invoice_number; the value follows those settings, as the PDF does. "
  + "Both are null when the document asks for no payment under a reference: no number yet (a draft), a credit note, a quote, a proforma, a delivery note, "
  + "an invoice debited by Autogiro. "
  + "An incoming payment is matched under either form."
)

_NO_PAYMENT_REFERENCE: Final[dict[str, Any]] = {"payment_reference": None, "payment_reference_type": None}


def _asks_for_payment(row: Mapping[str, Any]) -> bool:
  """Whether the row is a numbered document that asks the customer for a payment: the PDF's own rule for which documents
  need a payee, and a number to build the reference from."""
  if not js_trim(row.get("invoice_number") or ""):
    return False
  return invoice_requires_payment_account(
    {
      "credited_invoice_id": row.get("credited_invoice_id"),
      "document_type": row.get("document_type") or "invoice",
      "total": to_double(row["total"]) if row.get("total") is not None else 0,
    }
  )


def invoice_payment_reference_fields(row: Mapping[str, Any], facts: Mapping[str, Any], company: Mapping[str, Any] | None) -> dict[str, Any]:
  """invoicePaymentReferenceFields: the two fields for one invoice. `facts` holds the invoice's own frozen payee
  (`payment_details`, None = the company's default), `autogiro_payer_number` and the customer's `language`. `company` is
  the settings row as stored (the payee is applied here); None when the company has none, which prints no giro and so no
  OCR."""
  if not _asks_for_payment(row) or invoice_autogiro_payer_number(facts):
    return dict(_NO_PAYMENT_REFERENCE)
  printed = company_with_invoice_payment_account(company, row.get("currency") or "SEK", facts.get("payment_details")) if company else {}
  # The PDF's language rule: the customer's, Swedish by default.
  reference = invoice_payment_reference(printed, row.get("invoice_number"), "en" if facts.get("language") == "en" else "sv")
  if not reference.reference:
    return dict(_NO_PAYMENT_REFERENCE)
  return {"payment_reference": reference.reference, "payment_reference_type": reference.type}


_UNREAD: Final[Any] = object()


async def with_payment_reference(
  session: AsyncSession, company_id: UUID | str, rows: Sequence[Mapping[str, Any]], *, company: Mapping[str, Any] | None = _UNREAD
) -> list[dict[str, Any]]:
  """withPaymentReference: `rows` with the two fields added, the one projection every door reads them through. Reads the
  company's settings and the rows' own facts only when a row can carry a reference (a list of drafts costs nothing). A
  failed read raises: a reference is never reported from guessed settings. A door that already holds the settings row
  passes it as `company` and saves that read."""
  ids = [str(row["id"]) for row in rows if _asks_for_payment(row)]
  if not ids:
    return [{**row, **_NO_PAYMENT_REFERENCE} for row in rows]

  settings = (
    await select_one(session, "SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)}) if company is _UNREAD else company
  )
  found = (
    (
      await session.execute(
        text("""
          SELECT i.id, i.payment_details, i.autogiro_payer_number, cu.language FROM invoices i LEFT JOIN customers cu ON cu.id = i.customer_id
          WHERE i.company_id = CAST(:c AS uuid) AND i.id = ANY(CAST(:ids AS uuid[]))
        """),
        {"c": str(company_id), "ids": ids},
      )
    )
    .mappings()
    .all()
  )
  facts_by_id = {str(fact["id"]): pg_row(fact) for fact in found}
  # A row the facts read did not return (deleted in between) reports no reference: its payee and its Autogiro state are
  # unknown.
  return [
    {**row, **(invoice_payment_reference_fields(row, facts, settings) if (facts := facts_by_id.get(str(row["id"]))) is not None else _NO_PAYMENT_REFERENCE)}
    for row in rows
  ]
