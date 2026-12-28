"""src/lib/invoices/peppol-document.ts (ported early by invoicing.api.01): load an invoice and its company settings and
run the BIS Billing 3 generator on them, for the Peppol routes and services.

A refusal comes back as a ready-built response plus its registry code (and, for a failed preflight, the issue codes),
so a caller can log it without reading the body.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.common.errors import error_response_from_code
from api.common.http import private_no_store
from api.invoices.peppol_bis_billing import generate_peppol_bis_billing_invoice
from api.invoices.rows import select_invoice_with_customer_and_items, select_one
from api.mailer.service import EmailAttachment

PEPPOL_CUSTOMER_MISSING_MESSAGE_SV = "Fakturan saknar en kund som kan användas för Peppol-export."
PEPPOL_CUSTOMER_MISSING_MESSAGE_EN = "The invoice has no customer available for Peppol export."


@dataclass(frozen=True, slots=True)
class PeppolRefusal:
  code: str
  response: Response
  issues: list[str] | None = None
  ok: Literal[False] = False


@dataclass(frozen=True, slots=True)
class LoadedPeppolDocument:
  document: dict[str, Any]
  invoice: dict[str, Any]
  company: dict[str, Any]
  ok: Literal[True] = True


async def fetch_peppol_record_rows(session: AsyncSession, company_id: UUID | str, invoice_id: str) -> dict[str, Any]:
  """{ok: True, invoice (with customer and items), company} or {ok: False, code: INVOICE_NOT_FOUND |
  INVOICE_SEND_COMPANY_SETTINGS_MISSING}, with the explicit company isolation of the other invoice routes."""
  try:
    async with session.begin_nested():
      invoice = await select_invoice_with_customer_and_items(session, invoice_id, company_id)
  except DBAPIError:
    invoice = None
  if invoice is None:
    return {"ok": False, "code": "INVOICE_NOT_FOUND"}
  try:
    async with session.begin_nested():
      company = await select_one(session, "SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
  except DBAPIError:
    company = None
  if company is None:
    return {"ok": False, "code": "INVOICE_SEND_COMPANY_SETTINGS_MISSING"}
  return {"ok": True, "invoice": invoice, "company": company}


def generate_peppol_document(
  invoice: dict[str, Any], company: dict[str, Any], attachments: Sequence[EmailAttachment] = (), *, preview: bool = False
) -> dict[str, Any]:
  """The generator on loaded records: the generated document, {ok: False, reason: 'customer_missing'} or {ok: False,
  reason: 'invalid', issues}. `attachments` are the invoice's files (crm#1545), embedded in the message; `preview` renders
  a draft with a placeholder number (accounted#44)."""
  if not invoice.get("customer"):
    return {"ok": False, "reason": "customer_missing"}
  document = generate_peppol_bis_billing_invoice(invoice, invoice["customer"], invoice.get("items") or [], company, attachments, preview=preview)
  if not document["ok"]:
    return {"ok": False, "reason": "invalid", "issues": document["issues"]}
  return document


def peppol_issue_details(issues: list[dict[str, str]]) -> list[dict[str, str]]:
  """The issue list as the error envelope's details carry it."""
  return [{"code": i["code"], "field": i["field"], "message_sv": i["messageSv"], "message_en": i["messageEn"]} for i in issues]


def generate_peppol_document_or_response(
  invoice: dict[str, Any], company: dict[str, Any], log: Any, request_id: str, *, preview: bool = False
) -> dict[str, Any] | PeppolRefusal:
  """The generated document, or a failed preflight as the structured, field-addressable VALIDATION_ERROR envelope."""
  document = generate_peppol_document(invoice, company, preview=preview)
  if document["ok"]:
    return document
  if document["reason"] == "customer_missing":
    return PeppolRefusal(
      code="VALIDATION_ERROR",
      response=private_no_store(
        error_response_from_code(
          "VALIDATION_ERROR",
          log,
          request_id=request_id,
          message_sv=PEPPOL_CUSTOMER_MISSING_MESSAGE_SV,
          message_en=PEPPOL_CUSTOMER_MISSING_MESSAGE_EN,
          details={"field": "invoice.customer"},
        )
      ),
    )
  issues = document["issues"]
  first = issues[0] if issues else None
  return PeppolRefusal(
    code="VALIDATION_ERROR",
    issues=[i["code"] for i in issues],
    response=private_no_store(
      error_response_from_code(
        "VALIDATION_ERROR",
        log,
        request_id=request_id,
        message_sv=first["messageSv"] if first else None,
        message_en=first["messageEn"] if first else None,
        details={"issues": peppol_issue_details(issues)},
      )
    ),
  )


async def load_peppol_records(session: AsyncSession, company_id: UUID | str, invoice_id: str, log: Any, request_id: str) -> dict[str, Any] | PeppolRefusal:
  rows = await fetch_peppol_record_rows(session, company_id, invoice_id)
  if not rows["ok"]:
    return PeppolRefusal(code=rows["code"], response=private_no_store(error_response_from_code(rows["code"], log, request_id=request_id)))
  return rows


async def load_peppol_document(
  session: AsyncSession, company_id: UUID | str, invoice_id: str, log: Any, request_id: str, *, preview: bool = False
) -> LoadedPeppolDocument | PeppolRefusal:
  """Load and generate. `preview` is for the download only: it lets a draft without a number through as a marked preview
  that staging refuses."""
  records = await load_peppol_records(session, company_id, invoice_id, log, request_id)
  if isinstance(records, PeppolRefusal):
    return records
  generated = generate_peppol_document_or_response(records["invoice"], records["company"], log, request_id, preview=preview)
  if isinstance(generated, PeppolRefusal):
    return generated
  return LoadedPeppolDocument(document=generated, invoice=records["invoice"], company=records["company"])
