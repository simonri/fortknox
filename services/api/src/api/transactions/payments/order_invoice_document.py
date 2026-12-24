"""The supplier's own invoice beside the payment made from it (port of src/lib/payments/orders/invoice-document.ts): what the document
states (the account, the OCR or reference, the amount, the due date) and whether the payment pays what it states.

The dry run of a prepare answers these facts per line, and the approve dialog reads the same columns off an order's invoice (the web's
copy of this module), so both call the same thing "the same account". A person checks the payment against the document before signing
it; a changed account on an otherwise familiar invoice is the classic invoice fraud, and the document is where it shows.

"Stated" means supplier_invoices.payee_* and payment_reference: what the scan, Peppol or a person read off this document. The supplier
card is not the document and never answers here.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.transactions.payments.supplier_payee import digits, giro_message

type DocumentCheck = Literal["same", "differs", "missing"]
"""same: the payment pays what the document states; differs: it pays something else; missing: the document states nothing to compare."""


class DocumentChecks(TypedDict):
  payee: DocumentCheck
  reference: DocumentCheck


class InvoiceDocumentFacts(TypedDict):
  document_id: str | None
  """The supplier's document (document_attachments), when one is attached."""
  mime_type: str | None
  file_name: str | None
  payee: str | None
  """The account the document states, as a label ("BG 5050-1055"); None when it states none."""
  reference: str | None
  """The OCR or reference the document states, as read; None when it states none."""
  amount: Decimal | None
  """The invoice's total and due date, as on the document."""
  currency: str | None
  due_date: str | None


_WS = js_re(r"\s+")
_OCR = js_re(r"^[\d\s-]+$")
_SEPARATOR = js_re(r"[^0-9A-Z]")


def stated_payee_label(source: Mapping[str, Any]) -> str | None:
  """statedPayeeLabel: the account the document states, in the order the payment rules read it (bankgiro, plusgiro, clearing and
  account, IBAN) and labelled the way the payment's own account is ("BG 5050-1055", "PG 12345-6", "8327 9123456789"). Not validated:
  a mistyped giro on the document is shown as stated, which is exactly when a person should look."""
  if bg := digits(source.get("payee_bankgiro")):
    return f"BG {bg[:-4]}-{bg[-4:]}" if len(bg) > 4 else f"BG {bg}"
  if pg := digits(source.get("payee_plusgiro")):
    return f"PG {pg[:-1]}-{pg[-1:]}" if len(pg) > 1 else f"PG {pg}"
  clearing, account = digits(source.get("payee_clearing")), digits(source.get("payee_account"))
  if clearing or account:
    return js_trim(f"{clearing} {account}")
  return _WS.sub("", source.get("payee_iban") or "").upper() or None


def reference_label(reference: str) -> str:
  """referenceLabel: "OCR 4400112233" for a reference of digits, else the reference as written."""
  return f"OCR {digits(reference)}" if _OCR.search(reference) else reference


def _amount(total: Any) -> Decimal | None:
  if total is None or total == "":
    return None
  try:
    amount = Decimal(str(total))
  except InvalidOperation:
    return None
  return amount if amount.is_finite() else None


def invoice_document_facts(source: Mapping[str, Any]) -> InvoiceDocumentFacts:
  document_id, due_date = source.get("document_id"), source.get("due_date")
  document = source.get("document") or {}
  return {
    "document_id": None if document_id is None else str(document_id),
    "mime_type": document.get("mime_type"),
    "file_name": document.get("file_name"),
    "payee": stated_payee_label(source),
    "reference": js_trim(source.get("payment_reference") or "") or None,
    "amount": _amount(source.get("total")),
    "currency": source.get("currency"),
    "due_date": None if due_date is None else str(due_date),
  }


def _comparable(value: str) -> str:
  """Case, spaces and separators never make two accounts or references different."""
  return _SEPARATOR.sub("", value.upper())


def _check(paid: str | None, stated: str | None) -> DocumentCheck:
  if not stated or not _comparable(stated):
    return "missing"
  return "same" if paid and _comparable(paid) == _comparable(stated) else "differs"


def _check_reference(paid: str | None, stated: str | None, type_: str | None) -> DocumentCheck:
  """The reference check also takes the stated reference as the giro message carries it (giro_message) when the payment sends a message:
  a long invoice number goes out cut to the message field, and that is still the reference the document states. An OCR is never cut, so
  it is compared whole: two OCR numbers that share a start are two references."""
  result = _check(paid, stated)
  if result != "differs" or type_ != "message" or not paid or not stated or not _comparable(paid):
    return result
  return "same" if _comparable(paid) == _comparable(giro_message(stated)) else "differs"


def check_against_document(paid: Mapping[str, Any], facts: Mapping[str, Any]) -> DocumentChecks:
  """checkAgainstDocument: whether a payment pays the account and the reference the document states. `paid` holds `payee`, the payment's
  account label, `reference`, the value the bank gets (the OCR digits, or the invoice number as a message), and `referenceType`,
  which of the two it is ('ocr' or 'message')."""
  return {
    "payee": _check(paid.get("payee"), facts["payee"]),
    "reference": _check_reference(paid.get("reference"), facts["reference"], paid.get("referenceType")),
  }


async def load_invoice_document_facts(session: AsyncSession, company_id: UUID | str, invoice_ids: Sequence[UUID | str]) -> dict[str, InvoiceDocumentFacts]:
  """loadInvoiceDocumentFacts: the facts of each invoice, by id. A failed read raises, like every other read of the prepare: a preview
  that quietly lost the document would look like an invoice that never had one."""
  if not invoice_ids:
    return {}
  rows = await session.execute(
    text("""
      SELECT si.id, si.document_id, si.payee_bankgiro, si.payee_plusgiro, si.payee_clearing, si.payee_account, si.payee_iban,
             si.payment_reference, si.total, si.currency, si.due_date, d.mime_type, d.file_name
        FROM supplier_invoices si LEFT JOIN document_attachments d ON d.id = si.document_id
       WHERE si.company_id = :c AND si.id = ANY(CAST(:ids AS uuid[]))
    """),
    {"c": company_id, "ids": [str(id_) for id_ in invoice_ids]},
  )
  return {
    str(row["id"]): invoice_document_facts({**row, "document": {"mime_type": row["mime_type"], "file_name": row["file_name"]}}) for row in rows.mappings()
  }


def with_invoice_document(line: Mapping[str, Any], documents: Mapping[str, InvoiceDocumentFacts]) -> Mapping[str, Any]:
  """withInvoiceDocument: a dry-run line with its invoice's document beside it (`document`: the facts and how the payment compares),
  when the invoice was read. Additive: a line without it is the line as before."""
  facts = documents.get(str(line.get("supplier_invoice_id")))
  if facts is None:
    return line
  reference = line.get("reference") or {}
  paid = {"payee": (line.get("payee") or {}).get("label"), "reference": reference.get("value"), "referenceType": reference.get("type")}
  return {**line, "document": {**facts, "checks": check_against_document(paid, facts)}}
