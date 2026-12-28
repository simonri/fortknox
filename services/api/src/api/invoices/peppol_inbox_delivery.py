"""src/lib/invoices/peppol-inbox-delivery.ts: hand a routed inbound Peppol document to the supplier-invoice inbox.

Follows the mail-hunt precedent (lib/receipt-hunt/ingest.ts): core archives the underlag through upload_document() and
inserts the inbox row directly, with the extraction already filled in from the structured UBL, so no AI pass runs and
the reviewer sees exactly what the sender wrote.

What is archived:
- the exact received XML, always, as a WORM document (upload_source 'e_invoice', extractionOwner 'none'): that is the
  räkenskapsinformation;
- an embedded PDF rendering, when the sender attached one, as the document the inbox shows (people read PDFs, not UBL).

No inbox item without the archived XML: when the exact document is not in hand yet the delivery is held (the row stays
routed, `last_error` says why) and the reprocessing pass files it once the XML has been fetched. There is no JSON-only
rendition to fall back on; an item pointing at no document would be a supplier invoice without its underlag.

Amounts are computed as the TS computed them, in doubles, and rounded with round_ore.
"""

import binascii
import re
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import document_service
from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.js_json import js_stringify, to_js_value
from api.common.port_stub import PortStub
from api.documents import arrivals
from api.documents.arrivals import ArrivalOriginalRef, ArrivalOutputInput
from api.invoices.peppol_inbound import PEPPOL_INBOUND_AWAITING_OWNER, PEPPOL_INBOUND_AWAITING_XML, PeppolInboundDelivery, PeppolInboundDeliveryResult
from api.invoices.peppol_inbound_ubl import PeppolInboundDocument, PeppolInboundLine
from api.money import from_double, js_math_round, round_ore, to_double
from api.suppliers import match as supplier_match


def _format_giro(digits: str | None) -> str | None:
  if not digits:
    return None
  # Bankgiro 7-8 digits: XXX-XXXX / XXXX-XXXX; plusgiro: digits with a final check digit after the hyphen. Both follow
  # the inbox's "with hyphen" rule.
  if len(digits) == 7:
    return f"{digits[:3]}-{digits[3:]}"
  if len(digits) == 8:
    return f"{digits[:4]}-{digits[4:]}"
  return f"{digits[:-1]}-{digits[-1:]}"


def _math_round(value: Decimal) -> Decimal:
  """Math.round of the double, its sign kept (Math.round(-0.4) is -0)."""
  return from_double(js_math_round(to_double(value)))


def _line_to_extracted(line: PeppolInboundLine, sign: int) -> dict[str, Any]:
  quantity = line.quantity if line.quantity is not None else Decimal(1)
  if line.line_extension_amount is not None:
    line_total = line.line_extension_amount
  elif line.price_amount is not None:
    line_total = round_ore(to_double(line.price_amount) * to_double(quantity))
  else:
    line_total = Decimal(0)
  return {
    "description": line.name or line.description or line.sellers_item_id or "",
    "quantity": quantity,
    "unitPrice": round_ore(to_double(line.price_amount) * sign) if line.price_amount is not None else None,
    "lineTotal": round_ore(to_double(line_total) * sign),
    "vatRate": _math_round(line.vat_percent) if line.vat_percent is not None else None,
    "accountSuggestion": None,
  }


_BIC = re.compile(r"[A-Z]{6}[A-Z0-9]{2}(?:[A-Z0-9]{3})?")


def peppol_document_to_extraction(document: PeppolInboundDocument) -> dict[str, Any]:
  """Map the UBL reading onto the inbox's extraction shape (InvoiceExtractionResult, camelCase as stored in
  extracted_data). Credit notes are expressed as negative amounts, which is how the inbox/supplier-invoice flow already
  represents a credit from the supplier."""
  sign = -1 if document.document_type == "CreditNote" else 1
  bankgiro = next((m.bankgiro for m in document.payment_means if m.bankgiro), None)
  plusgiro = next((m.plusgiro for m in document.payment_means if m.plusgiro), None)
  iban = next((m.iban for m in document.payment_means if m.iban), None)
  # The branch id next to an IBAN is the BIC; next to a giro it is SE:BANKGIRO or a BBAN marker.
  bic = next(
    (m.branch_id.upper() for m in document.payment_means if m.iban and m.branch_id and _BIC.fullmatch(m.branch_id.upper())),
    None,
  )
  payment_reference = next((m.payment_id for m in document.payment_means if m.payment_id), None)
  supplier = document.supplier
  postal_line = " ".join(part for part in (supplier.postal_zone, supplier.city) if part) or None
  address_parts = [
    part
    for part in (
      supplier.street,
      supplier.additional_street,
      postal_line,
      supplier.country_code if supplier.country_code and supplier.country_code.upper() != "SE" else None,
    )
    if part
  ]

  vat_breakdown = [
    {
      "rate": _math_round(s.percent),
      "base": round_ore(to_double(s.taxable_amount) * sign),
      "amount": round_ore(to_double(s.tax_amount) * sign),
    }
    for s in document.tax_subtotals
    if s.percent is not None and s.taxable_amount is not None and s.tax_amount is not None
  ]

  totals = document.totals
  subtotal = totals.tax_exclusive if totals.tax_exclusive is not None else totals.line_extension
  vat_amount = totals.tax_amount
  total = totals.payable if totals.payable is not None else totals.tax_inclusive

  invoice: dict[str, Any] = {
    "invoiceNumber": document.document_id or None,
    "invoiceDate": document.issue_date,
    "dueDate": document.due_date,
    "paymentReference": payment_reference,
    "currency": document.currency if document.currency is not None else "SEK",
  }
  if document.document_type == "CreditNote":
    # One referenced invoice is the one credited; several (one credit note for many invoices) leave the choice to a
    # person.
    invoice["creditedInvoiceNumber"] = document.billing_references[0] if len(document.billing_references) == 1 else None

  return {
    # A UBL CreditNote says what it is: the inbox routes it to crediting the invoice in cac:BillingReference, never to
    # a new payable (issue #2980).
    "documentKind": "credit_note" if document.document_type == "CreditNote" else "supplier_invoice",
    "legibility": "good",
    "supplier": {
      "name": supplier.name,
      "orgNumber": supplier.org_number,
      "vatNumber": supplier.vat_number,
      "address": ", ".join(address_parts) if address_parts else None,
      "bankgiro": _format_giro(bankgiro),
      "plusgiro": _format_giro(plusgiro),
      "iban": iban,
      "bic": bic,
    },
    "invoice": invoice,
    "lineItems": [_line_to_extracted(line, sign) for line in document.lines],
    "totals": {
      "subtotal": round_ore(to_double(subtotal) * sign) if subtotal is not None else None,
      "vatAmount": round_ore(to_double(vat_amount) * sign) if vat_amount is not None else None,
      "total": round_ore(to_double(total) * sign) if total is not None else None,
      "roundingAmount": round_ore(to_double(totals.payable_rounding) * sign) if totals.payable_rounding is not None and totals.payable_rounding != 0 else None,
    },
    "vatBreakdown": vat_breakdown,
    # Structured e-invoice: the numbers are the sender's own, not a model's reading.
    "confidence": 1,
  }


_UNSAFE_FILENAME = re.compile(r"[^A-Za-z0-9._-]+")
_EDGE_HYPHENS = re.compile(r"^-+|-+$")


def _safe_filename(base: str, extension: str) -> str:
  cleaned = _EDGE_HYPHENS.sub("", _UNSAFE_FILENAME.sub("-", base))[:80] or "peppol"
  return f"{cleaned}.{extension}"


_NOT_BASE64 = re.compile(r"[^A-Za-z0-9+/\-_]")


def _node_base64_decode(value: str) -> bytes:
  """Buffer.from(value, 'base64'): characters outside the alphabets (standard and URL-safe) are skipped and the
  padding is optional."""
  cleaned = _NOT_BASE64.sub("", value.split("=", 1)[0]).replace("-", "+").replace("_", "/")
  usable = len(cleaned) - (len(cleaned) % 4 == 1)
  cleaned = cleaned[:usable]
  return binascii.a2b_base64(cleaned + "=" * (-len(cleaned) % 4))


async def _first_or_none(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """A read whose error the TS ignored (`const { data } = await ...`): a refused statement reads as no row."""
  try:
    async with session.begin_nested():
      row = (await session.execute(text(sql), params)).mappings().first()
  except DBAPIError:
    return None
  return dict(row) if row is not None else None


async def resolve_peppol_inbox_owner(session: AsyncSession, company_id: str, provider: str) -> str | None:
  """Who the inbox row belongs to: the member who registered, else the company's first owner."""
  registration = await _first_or_none(
    session,
    """
      SELECT user_id FROM peppol_registrations
      WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND provider = :p AND status = 'registered'
      LIMIT 1
    """,
    {"c": company_id, "p": provider},
  )
  if registration is not None and registration["user_id"]:
    return str(registration["user_id"])

  owner = await _first_or_none(
    session,
    """
      SELECT user_id FROM company_members
      WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND role = 'owner'
      ORDER BY created_at ASC
      LIMIT 1
    """,
    {"c": company_id},
  )
  return str(owner["user_id"]) if owner is not None and owner["user_id"] is not None else None


_EXISTING_ITEM_SQL = """
  SELECT id, document_id, channel_context FROM invoice_inbox_items
  WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND source = 'peppol' AND channel_context->>'peppol_document_id' = :d
"""


async def record_peppol_arrival(
  session: AsyncSession, delivery: PeppolInboundDelivery, *, xml_document_id: str | None, pdf_document_id: str | None, inbox_item_id: str
) -> None:
  """The arrival of one inbound e-invoice. The original is the exact received XML, which the delivery has already
  archived as a document: the arrival points at that document's bytes instead of storing them twice. Best effort:
  record_arrival logs its own failures, and nothing here holds the delivery."""
  row, company_id, document = delivery.row, delivery.company_id, delivery.document
  xml: dict[str, Any] | None = None
  if xml_document_id:
    xml = await _first_or_none(
      session,
      """
        SELECT storage_path, sha256_hash, mime_type, file_size_bytes FROM document_attachments
        WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)
      """,
      {"id": xml_document_id, "c": company_id},
    )
  endpoint = document.supplier.endpoint
  original_ref: ArrivalOriginalRef | None = None
  if xml is not None and xml["storage_path"]:
    original_ref = {"path": xml["storage_path"], "sha256": xml["sha256_hash"], "mime": xml["mime_type"], "size": xml["file_size_bytes"]}
  recorded = await arrivals.record_arrival(
    session,
    {
      "company_id": company_id,
      "source": "peppol",
      "source_ref": row["provider_document_id"],
      "received_at": row["received_at"],
      "sender": {
        "name": document.supplier.name,
        "endpoint": f"{endpoint.scheme}:{endpoint.identifier}" if endpoint is not None else None,
        "org_number": document.supplier.org_number,
        "vat_number": document.supplier.vat_number,
      },
      "fetched_by": {"type": "system", "label": "peppol-inbound"},
      "source_meta": {
        "provider": row["provider"],
        "peppol_inbound_document_id": row["id"],
        "document_type": document.document_type,
        "invoice_number": document.document_id or None,
        "xml_document_id": xml_document_id,
        "xml_sha256": row["xml_sha256"],
      },
      "original_ref": original_ref,
    },
  )
  if recorded is None:
    return
  outputs: list[ArrivalOutputInput] = []
  if xml_document_id:
    outputs.append({"kind": "document", "id": xml_document_id, "role": "xml"})
  if pdf_document_id:
    outputs.append({"kind": "document", "id": pdf_document_id, "role": "rendering"})
  outputs.append({"kind": "inbox_item", "id": inbox_item_id, "role": "rendering" if pdf_document_id else "xml"})
  await arrivals.link_arrival_outputs(session, recorded["arrival"], outputs)


async def deliver_peppol_document_to_inbox(session: AsyncSession, delivery: PeppolInboundDelivery) -> PeppolInboundDeliveryResult:
  """The deliverer used by the inbound sync. Idempotent on the provider document id via the inbox's per-channel unique
  index: a replay returns the existing inbox item instead of a second one."""
  row, company_id, document, xml = delivery.row, delivery.company_id, delivery.document, delivery.xml

  existing_item = await _first_or_none(session, _EXISTING_ITEM_SQL, {"c": company_id, "d": row["provider_document_id"]})
  if existing_item is not None:
    context = existing_item.get("channel_context")
    xml_document_id = context.get("peppol_xml_document_id") if isinstance(context, dict) else None
    return PeppolInboundDeliveryResult(
      inbox_item_id=str(existing_item["id"]),
      xml_document_id=xml_document_id if xml_document_id is not None else row["xml_document_id"],
    )

  # Nothing to archive yet: hold rather than file an item with no document.
  if not row["xml_document_id"] and not xml:
    return PeppolInboundDeliveryResult(inbox_item_id=None, xml_document_id=None, hold_reason=PEPPOL_INBOUND_AWAITING_XML)

  # No member to own the item is a configuration state of the company, not a fault of the document: hold and try again
  # later, do not page.
  user_id = await resolve_peppol_inbox_owner(session, company_id, row["provider"])
  if not user_id:
    return PeppolInboundDeliveryResult(inbox_item_id=None, xml_document_id=None, hold_reason=PEPPOL_INBOUND_AWAITING_OWNER)

  kind = "kreditnota" if document.document_type == "CreditNote" else "faktura"
  base_name = f"peppol-{kind}-{document.document_id or row['provider_document_id']}"
  metadata = {"upload_source": "e_invoice", "dedupeByContent": True, "extractionOwner": "none"}

  # 1. The exact received XML, always archived.
  xml_document_id: str | None = row["xml_document_id"]
  if not xml_document_id and xml:
    archived = await document_service.upload_document(
      session, user_id, company_id, {"name": _safe_filename(base_name, "xml"), "buffer": xml.encode("utf-8"), "type": "application/xml"}, dict(metadata)
    )
    xml_document_id = str(archived["id"])

  # 2. An embedded PDF rendering, when the sender attached one.
  pdf_document_id: str | None = None
  pdf = next((a for a in document.attachments if a.base64 and (a.mime_type or "").lower() == "application/pdf"), None)
  if pdf is not None and pdf.base64:
    try:
      content = _node_base64_decode(pdf.base64)
      if content:
        async with session.begin_nested():
          rendered = await document_service.upload_document(
            session,
            user_id,
            company_id,
            {"name": pdf.filename or _safe_filename(base_name, "pdf"), "buffer": content, "type": "application/pdf"},
            dict(metadata),
          )
        pdf_document_id = str(rendered["id"])
    except PortStub:
      raise
    except Exception:
      # A broken attachment must not keep the invoice out of the inbox; the XML archive and the structured data stand
      # on their own.
      pdf_document_id = None

  extracted = peppol_document_to_extraction(document)
  matched_supplier_id = await supplier_match.match_supplier_id(
    session,
    company_id,
    {"orgNumber": extracted["supplier"]["orgNumber"], "vatNumber": extracted["supplier"]["vatNumber"], "name": extracted["supplier"]["name"]},
  )

  endpoint = document.supplier.endpoint
  channel_context = {
    "channel": "peppol",
    "peppol_provider": row["provider"],
    "peppol_document_id": row["provider_document_id"],
    "peppol_document_type": document.document_type,
    "peppol_sender_endpoint": f"{endpoint.scheme}:{endpoint.identifier}" if endpoint is not None else None,
    "peppol_xml_document_id": xml_document_id,
  }

  try:
    async with session.begin_nested():
      item_id = (
        await session.execute(
          text("""
            INSERT INTO invoice_inbox_items (company_id, user_id, document_id, source, status, extracted_data, extraction_skipped,
                                             matched_supplier_id, email_from, email_received_at, channel_context)
            VALUES (CAST(CAST(:c AS text) AS uuid), CAST(CAST(:u AS text) AS uuid), CAST(CAST(:doc AS text) AS uuid), 'peppol', 'received',
                    CAST(:extracted AS jsonb), false, CAST(CAST(:supplier AS text) AS uuid), :email_from,
                    CAST(CAST(:received_at AS text) AS timestamptz), CAST(:context AS jsonb))
            RETURNING id
          """),
          {
            "c": company_id,
            "u": user_id,
            "doc": pdf_document_id or xml_document_id,
            "extracted": js_stringify(to_js_value(extracted)),
            "supplier": matched_supplier_id,
            "email_from": document.supplier.name,
            "received_at": row["received_at"],
            "context": js_stringify(to_js_value(channel_context)),
          },
        )
      ).scalar_one()
  except DBAPIError as e:
    # The per-channel unique index did its job under a concurrent run.
    if pg_error_code(e) == "23505":
      raced = await _first_or_none(session, _EXISTING_ITEM_SQL, {"c": company_id, "d": row["provider_document_id"]})
      if raced is not None:
        return PeppolInboundDeliveryResult(inbox_item_id=str(raced["id"]), xml_document_id=xml_document_id)
    raise RuntimeError(f"Failed to create inbox item for inbound Peppol document: {pg_error_message(e)}") from e
  inbox_item_id = str(item_id)
  try:
    async with session.begin_nested():
      await record_peppol_arrival(session, delivery, xml_document_id=xml_document_id, pdf_document_id=pdf_document_id, inbox_item_id=inbox_item_id)
  except PortStub:
    raise
  except Exception:
    pass
  return PeppolInboundDeliveryResult(inbox_item_id=inbox_item_id, xml_document_id=xml_document_id)
