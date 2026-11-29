"""Port of src/lib/invoices/__tests__/peppol-inbox-delivery.test.ts (10): handing a routed inbound Peppol document to
the supplier-invoice inbox (invoicing.api.09).

The TS mocked uploadDocument and matchSupplierId and queued the Supabase answers. Here upload_document and
match_supplier_id are spies (the upload spy archives a real document_attachments row, so the inbox item's foreign key
holds), and the registration, owner and inbox rows are real.
"""

import base64
import dataclasses
import json
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping import document_service
from api.invoices import peppol_inbox_delivery
from api.invoices.peppol_inbound import PeppolInboundDelivery, PeppolInboundDeliveryResult
from api.invoices.peppol_inbound_ubl import PeppolInboundAttachment, parse_ubl_json_document
from api.invoices.peppol_inbox_delivery import deliver_peppol_document_to_inbox, peppol_document_to_extraction
from api.models.user import User
from api.suppliers import match as supplier_match
from api.tests.banking.match_fakes import insert_supplier
from api.tests.invoicing.conftest import insert_document, set_role
from api.tests.invoicing.peppol_rows import insert_inbound, insert_registration
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

QVALIA_MESSAGE: dict[str, Any] = json.loads((Path(__file__).parent / "fixtures" / "qvalia-inbound-invoice.json").read_text("utf-8"))
DOCUMENT = parse_ubl_json_document(QVALIA_MESSAGE)
assert DOCUMENT is not None
XML = "<Invoice><cbc:ID>20267497</cbc:ID></Invoice>"
DOCUMENT_ID = "a5845a11-4e5a-4700-bca3-e670a6cd8a79"


class TestPeppolDocumentToExtraction:
  def test_maps_the_qvalia_invoice_onto_the_inbox_extraction_shape_without_a_model(self) -> None:
    extracted = peppol_document_to_extraction(DOCUMENT)
    assert extracted["documentKind"] == "supplier_invoice"
    assert extracted["supplier"] == {
      "name": "Qvalia AB",
      "orgNumber": "5567321707",
      "vatNumber": "SE556732170701",
      "address": "Wallingatan 33 3tr, 11124 Stockholm",
      "bankgiro": None,
      "plusgiro": None,
      "iban": None,
      "bic": None,
    }
    assert extracted["invoice"] == {
      "invoiceNumber": "20267497",
      "invoiceDate": "2026-08-21",
      "dueDate": "2026-09-20",
      "paymentReference": None,
      "currency": "SEK",
    }
    assert extracted["totals"] == {"subtotal": 100, "vatAmount": 12, "total": 112, "roundingAmount": None}
    assert extracted["vatBreakdown"] == [{"rate": 12, "base": 100, "amount": 12}]
    assert extracted["confidence"] == 1
    assert extracted["lineItems"] == [
      {"description": "New test item", "quantity": 1, "unitPrice": 100, "lineTotal": 100, "vatRate": 12, "accountSuggestion": None}
    ]

  def test_formats_swedish_giro_numbers_with_a_hyphen_and_negates_credit_notes(self) -> None:
    credit = dataclasses.replace(
      DOCUMENT,
      document_type="CreditNote",
      payment_means=[dataclasses.replace(DOCUMENT.payment_means[0], bankgiro="9912346", payment_id="123456789")],
    )
    extracted = peppol_document_to_extraction(credit)
    assert extracted["documentKind"] == "credit_note"
    assert extracted["supplier"]["bankgiro"] == "991-2346"
    assert extracted["invoice"]["paymentReference"] == "123456789"
    assert extracted["totals"]["total"] == -112
    assert extracted["lineItems"][0]["lineTotal"] == -100
    assert extracted["vatBreakdown"][0] == {"rate": 12, "base": -100, "amount": -12}

  def test_carries_the_one_credited_invoice_number_of_a_credit_note_and_none_for_several(self) -> None:
    one = peppol_document_to_extraction(dataclasses.replace(DOCUMENT, document_type="CreditNote", billing_references=["F-1"]))
    assert one["invoice"]["creditedInvoiceNumber"] == "F-1"
    many = peppol_document_to_extraction(dataclasses.replace(DOCUMENT, document_type="CreditNote", billing_references=["F-1", "F-2"]))
    assert many["invoice"]["creditedInvoiceNumber"] is None
    assert "creditedInvoiceNumber" not in peppol_document_to_extraction(DOCUMENT)["invoice"]


class Uploads:
  """uploadDocument, spied: each call archives a real document_attachments row named like the file."""

  def __init__(self, session: AsyncSession) -> None:
    self.session = session
    self.calls: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
    self.ids: dict[str, str] = {}

  async def __call__(
    self, session: AsyncSession, user_id: str, company_id: str, file: dict[str, Any], metadata: dict[str, Any] | None = None
  ) -> dict[str, Any]:
    self.calls.append((user_id, company_id, file, dict(metadata or {})))
    document_id = str(await insert_document(session, UUID(company_id), UUID(user_id), file_name=file["name"]))
    self.ids["pdf" if file["name"].endswith(".pdf") else "xml"] = document_id
    return {"id": document_id}


@pytest.fixture
def uploads(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Uploads:
  spy = Uploads(session)
  monkeypatch.setattr(document_service, "upload_document", spy)
  return spy


@pytest_asyncio.fixture
async def supplier(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  """matchSupplierId, spied: answers a real supplier of the company."""
  supplier_id = str(await insert_supplier(session, company, user.id))
  calls: list[tuple[Any, ...]] = []

  async def match(session: AsyncSession, company_id: str, identity: Any) -> str:
    calls.append((company_id, identity))
    return supplier_id

  monkeypatch.setattr(supplier_match, "match_supplier_id", match)
  return {"id": supplier_id, "calls": calls}


async def inbox_items(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM invoice_inbox_items WHERE company_id = :c ORDER BY created_at, id"), {"c": company})
  return [dict(r) for r in rows.mappings().all()]


async def routed_row(session: AsyncSession, company: UUID, **overrides: Any) -> dict[str, Any]:
  values: dict[str, Any] = {"company_id": company, "status": "routed", "xml_payload": XML, **overrides}
  return await insert_inbound(session, QVALIA_MESSAGE, **values)


def delivery(row: dict[str, Any], company: UUID, *, document: Any = DOCUMENT, xml: str | None = XML) -> PeppolInboundDelivery:
  return PeppolInboundDelivery(row=row, company_id=str(company), document=document, xml=xml)


@pytest.mark.asyncio
class TestDeliverPeppolDocumentToInbox:
  async def test_archives_the_exact_xml_creates_the_inbox_item_with_structured_data_and_the_peppol_channel_context(
    self, session: AsyncSession, company: UUID, user: User, uploads: Uploads, supplier: dict[str, Any]
  ) -> None:
    await insert_registration(session, company, user.id)
    row = await routed_row(session, company)

    result = await deliver_peppol_document_to_inbox(session, delivery(row, company))

    items = await inbox_items(session, company)
    assert result == PeppolInboundDeliveryResult(inbox_item_id=str(items[0]["id"]), xml_document_id=uploads.ids["xml"])
    assert len(uploads.calls) == 1
    user_id, company_id, file, metadata = uploads.calls[0]
    assert (user_id, company_id) == (str(user.id), str(company))
    assert (file["name"], file["type"]) == ("peppol-faktura-20267497.xml", "application/xml")
    assert file["buffer"].decode("utf-8") == XML
    assert metadata == {"upload_source": "e_invoice", "dedupeByContent": True, "extractionOwner": "none"}
    assert supplier["calls"] == [(str(company), {"orgNumber": "5567321707", "vatNumber": "SE556732170701", "name": "Qvalia AB"})]

    inserted = items[0]
    assert (
      inserted["user_id"],
      str(inserted["document_id"]),
      inserted["source"],
      inserted["status"],
      inserted["extraction_skipped"],
      str(inserted["matched_supplier_id"]),
      inserted["email_from"],
    ) == (user.id, uploads.ids["xml"], "peppol", "received", False, supplier["id"], "Qvalia AB")
    assert inserted["channel_context"] == {
      "channel": "peppol",
      "peppol_provider": "qvalia",
      "peppol_document_id": DOCUMENT_ID,
      "peppol_document_type": "Invoice",
      "peppol_sender_endpoint": "0007:5567321707",
      "peppol_xml_document_id": uploads.ids["xml"],
    }
    assert inserted["extracted_data"]["confidence"] == 1
    assert inserted["extracted_data"]["totals"] == {"subtotal": 100, "vatAmount": 12, "total": 112, "roundingAmount": None}

  async def test_prefers_an_embedded_pdf_as_the_inbox_document_and_falls_back_to_the_first_owner(
    self, session: AsyncSession, company: UUID, user: User, uploads: Uploads, supplier: dict[str, Any]
  ) -> None:
    with_pdf = dataclasses.replace(
      DOCUMENT,
      attachments=[
        PeppolInboundAttachment(
          id="a1",
          description=None,
          filename="faktura.pdf",
          mime_type="application/pdf",
          base64=base64.b64encode(b"%PDF-1.4").decode(),
          external_uri=None,
        )
      ],
    )
    row = await routed_row(session, company)

    result = await deliver_peppol_document_to_inbox(session, delivery(row, company, document=with_pdf))

    items = await inbox_items(session, company)
    assert result == PeppolInboundDeliveryResult(inbox_item_id=str(items[0]["id"]), xml_document_id=uploads.ids["xml"])
    assert len(uploads.calls) == 2
    assert (uploads.calls[1][2]["name"], uploads.calls[1][2]["type"], uploads.calls[1][2]["buffer"]) == ("faktura.pdf", "application/pdf", b"%PDF-1.4")
    assert (str(items[0]["document_id"]), items[0]["user_id"]) == (uploads.ids["pdf"], user.id)

  async def test_never_files_an_inbox_item_without_the_archived_xml_holds_the_row_with_the_reason_instead(
    self, session: AsyncSession, company: UUID, uploads: Uploads, supplier: dict[str, Any]
  ) -> None:
    row = await routed_row(session, company, xml_payload=None, xml_sha256=None)
    result = await deliver_peppol_document_to_inbox(session, delivery(row, company, xml=None))
    assert result == PeppolInboundDeliveryResult(inbox_item_id=None, xml_document_id=None, hold_reason="awaiting xml")
    assert uploads.calls == []
    assert supplier["calls"] == []
    assert await inbox_items(session, company) == []

  async def test_holds_instead_of_raising_when_the_company_has_no_member_to_own_the_item(
    self, session: AsyncSession, company: UUID, user: User, uploads: Uploads, supplier: dict[str, Any]
  ) -> None:
    await set_role(session, company, user.id, "admin")
    row = await routed_row(session, company)
    result = await deliver_peppol_document_to_inbox(session, delivery(row, company))
    assert result == PeppolInboundDeliveryResult(inbox_item_id=None, xml_document_id=None, hold_reason="awaiting owner member")
    assert uploads.calls == []
    assert await inbox_items(session, company) == []

  async def test_files_a_document_whose_xml_was_archived_on_an_earlier_attempt_without_re_archiving_it(
    self, session: AsyncSession, company: UUID, user: User, uploads: Uploads, supplier: dict[str, Any]
  ) -> None:
    await insert_registration(session, company, user.id)
    earlier = str(await insert_document(session, company, user.id, file_name="peppol-faktura-20267497.xml"))
    row = await routed_row(session, company, xml_document_id=earlier)
    result = await deliver_peppol_document_to_inbox(session, delivery(row, company, xml=None))
    items = await inbox_items(session, company)
    assert result == PeppolInboundDeliveryResult(inbox_item_id=str(items[0]["id"]), xml_document_id=earlier)
    assert uploads.calls == []
    assert str(items[0]["document_id"]) == earlier

  async def test_is_idempotent_an_existing_inbox_item_for_the_provider_document_is_returned_nothing_re_archived(
    self, session: AsyncSession, company: UUID, user: User, uploads: Uploads, supplier: dict[str, Any]
  ) -> None:
    xml_document = str(await insert_document(session, company, user.id, file_name="peppol.xml"))
    existing = await self._existing_item(session, company, user, xml_document)
    row = await routed_row(session, company)
    result = await deliver_peppol_document_to_inbox(session, delivery(row, company))
    assert result == PeppolInboundDeliveryResult(inbox_item_id=existing, xml_document_id=xml_document)
    assert uploads.calls == []

  async def test_resolves_a_concurrent_insert_race_through_the_per_channel_unique_index(
    self, session: AsyncSession, company: UUID, user: User, uploads: Uploads, supplier: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_registration(session, company, user.id)
    raced = await self._existing_item(session, company, user, None)
    reads = {"n": 0}
    real = peppol_inbox_delivery._first_or_none

    async def first_read_misses(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
      # The concurrent run filed its item between this run's existence read and its insert.
      if sql is peppol_inbox_delivery._EXISTING_ITEM_SQL:
        reads["n"] += 1
        if reads["n"] == 1:
          return None
      return await real(session, sql, params)

    monkeypatch.setattr(peppol_inbox_delivery, "_first_or_none", first_read_misses)
    row = await routed_row(session, company)
    result = await deliver_peppol_document_to_inbox(session, delivery(row, company))
    assert result.inbox_item_id == raced

  @staticmethod
  async def _existing_item(session: AsyncSession, company: UUID, user: User, xml_document: str | None) -> str:
    context = {"channel": "peppol", "peppol_document_id": DOCUMENT_ID, "peppol_xml_document_id": xml_document}
    item_id = (
      await session.execute(
        text("""
          INSERT INTO invoice_inbox_items (company_id, user_id, source, status, document_id, channel_context)
          VALUES (:c, :u, 'peppol', 'received', CAST(:d AS uuid), CAST(:ctx AS jsonb)) RETURNING id
        """),
        {"c": company, "u": user.id, "d": xml_document, "ctx": json.dumps(context)},
      )
    ).scalar_one()
    return str(item_id)


def test_amounts_are_decimal() -> None:
  """Port-only: the extraction's amounts are Decimal (round_ore), never float."""
  extracted = peppol_document_to_extraction(DOCUMENT)
  assert isinstance(extracted["totals"]["total"], Decimal)
  assert isinstance(extracted["lineItems"][0]["lineTotal"], Decimal)
