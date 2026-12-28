"""Port of src/lib/invoices/__tests__/peppol-arrival.test.ts (3): an inbound e-invoice recorded as an arrival
(invoicing.delta.10).

The TS read the arrivals and arrival_outputs upserts from a table mock; here both are real rows. The upload spy and the
supplier match are test_peppol_inbox_delivery.py's.
"""

from typing import Any
from uuid import UUID

import pytest
from api.invoices.peppol_inbound import PeppolInboundDeliveryResult
from api.invoices.peppol_inbox_delivery import deliver_peppol_document_to_inbox, record_peppol_arrival
from api.models.user import User
from api.tests.invoicing.conftest import insert_document
from api.tests.invoicing.peppol_rows import insert_inbox_item, insert_registration, refuse_statement
from api.tests.invoicing.test_peppol_inbox_delivery import DOCUMENT_ID, Uploads, delivery, inbox_items, routed_row, supplier, uploads
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["supplier", "uploads"]

pytestmark = pytest.mark.asyncio


async def arrivals(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text("SELECT * FROM arrivals WHERE company_id = :c"), {"c": company})).mappings().all()]


async def outputs(session: AsyncSession, company: UUID) -> list[tuple[str, str, str]]:
  rows = await session.execute(text("SELECT output_kind, output_id, role FROM arrival_outputs WHERE company_id = :c ORDER BY position"), {"c": company})
  return [(kind, str(output_id), role) for kind, output_id, role in rows.all()]


class TestPeppolArrivals:
  async def test_records_the_e_invoice_as_an_arrival_pointing_at_the_archived_xml_and_links_the_xml_and_the_item(
    self, session: AsyncSession, company: UUID, user: User, uploads: Uploads, supplier: dict[str, Any]
  ) -> None:
    await insert_registration(session, company, user.id)
    row = await routed_row(session, company)

    result = await deliver_peppol_document_to_inbox(session, delivery(row, company))

    [item] = await inbox_items(session, company)
    xml_document = uploads.ids["xml"]
    assert result == PeppolInboundDeliveryResult(inbox_item_id=str(item["id"]), xml_document_id=xml_document)
    archived = (await session.execute(text("SELECT * FROM document_attachments WHERE id = :id"), {"id": xml_document})).mappings().one()
    [arrival] = await arrivals(session, company)
    assert (arrival["source"], arrival["source_ref"]) == ("peppol", DOCUMENT_ID)
    assert arrival["received_at"].isoformat() == "2026-08-21T13:55:00+00:00"
    assert arrival["sender"].items() >= {"name": "Qvalia AB", "org_number": "5567321707", "endpoint": "0007:5567321707"}.items()
    assert arrival["fetched_by"] == {"type": "system", "label": "peppol-inbound"}
    # The XML is stored once, as the document; the arrival points at it.
    assert (arrival["original_path"], arrival["original_sha256"], arrival["original_mime"], arrival["original_size"]) == (
      archived["storage_path"],
      archived["sha256_hash"],
      archived["mime_type"],
      archived["file_size_bytes"],
    )
    assert (
      arrival["source_meta"].items()
      >= {
        "provider": "qvalia",
        "peppol_inbound_document_id": row["id"],
        "document_type": "Invoice",
        "invoice_number": "20267497",
        "xml_document_id": xml_document,
      }.items()
    )
    assert await outputs(session, company) == [("document", xml_document, "xml"), ("inbox_item", str(item["id"]), "xml")]

  async def test_links_an_embedded_pdf_as_the_rendering_the_inbox_shows(self, session: AsyncSession, company: UUID, user: User) -> None:
    xml_document = str(await insert_document(session, company, user.id, file_name="peppol.xml"))
    pdf_document = str(await insert_document(session, company, user.id, file_name="faktura.pdf"))
    item = await insert_inbox_item(session, company, user.id)
    row = await routed_row(session, company)
    await record_peppol_arrival(session, delivery(row, company), xml_document_id=xml_document, pdf_document_id=pdf_document, inbox_item_id=item)
    assert await outputs(session, company) == [
      ("document", xml_document, "xml"),
      ("document", pdf_document, "rendering"),
      ("inbox_item", item, "rendering"),
    ]

  async def test_delivers_the_invoice_even_when_the_arrival_cannot_be_recorded(
    self, session: AsyncSession, company: UUID, user: User, uploads: Uploads, supplier: dict[str, Any]
  ) -> None:
    await insert_registration(session, company, user.id)
    row = await routed_row(session, company)
    await refuse_statement(session, "arrivals", when="INSERT", condition="true", sqlstate="42P01", message='relation "arrivals" does not exist')
    result = await deliver_peppol_document_to_inbox(session, delivery(row, company))
    [item] = await inbox_items(session, company)
    assert result == PeppolInboundDeliveryResult(inbox_item_id=str(item["id"]), xml_document_id=uploads.ids["xml"])
    assert await arrivals(session, company) == []
