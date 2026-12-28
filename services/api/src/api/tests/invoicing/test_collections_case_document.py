"""Port of src/lib/collections/__tests__/case-document.test.ts, over real rows and an in-memory documents bucket; the invoice's PDF
is rendered by the real render_invoice_pdf_buffer with the template spied on."""

import base64
import hashlib
from collections.abc import Awaitable
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.documents_bucket import StoredBlob
from api.invoices.collections_case_document import HandoverDocument, HandoverDocumentError, read_archived_document, resolve_handover_document
from api.invoices.collections_rows import read_rows
from api.mcp.connect_collections_contract import COLLECTIONS_MAX_DOCUMENT_CHARS
from api.models.user import User
from api.tests.bookkeeping.documents_fakes import FakeBucket
from api.tests.bookkeeping.documents_fakes import bucket_fixture as bucket_fixture
from api.tests.invoicing.conftest import RenderSpy, insert_customer, insert_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SENT = b"%PDF the copy the customer got"
RENDERED = b"%PDF-1.4 rendered copy"


def sha(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: UUID, bucket: FakeBucket) -> None:
    self.session, self.company, self.user, self.bucket = session, company, user, bucket

  async def document(self, data: bytes, file_name: str = "Faktura 1042.pdf") -> str:
    """An archived PDF: the row, with the hash recorded at upload, and its object."""
    document_id = uuid4()
    path = self.path(document_id)
    self.bucket.objects[path] = StoredBlob(data, "application/pdf")
    await self.session.execute(
      text("""
        INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash)
        VALUES (:id, :u, :c, :path, :name, :size, 'application/pdf', :sha)
      """),
      {"id": document_id, "u": self.user, "c": self.company, "path": path, "name": file_name, "size": len(data), "sha": sha(data)},
    )
    return str(document_id)

  def path(self, document_id: UUID | str) -> str:
    return f"documents/{self.company}/{document_id}.pdf"

  async def delivery(self, invoice_id: UUID, document_id: str, at: str, status: str = "sent") -> None:
    stamps = {"sent": at if status == "sent" else None, "failed": at if status == "failed" else None}
    await self.session.execute(
      text("""
        INSERT INTO invoice_deliveries (company_id, user_id, invoice_id, channel, status, to_addresses, subject, body_text, body_html,
                                        document_attachment_id, attachment_filename, attachment_content_type, attachment_sha256, sent_at, failed_at,
                                        retention_expires_at)
        VALUES (:c, :u, :i, 'email', :status, ARRAY['ekonomi@kundbolaget.test'], 'Faktura', 'Hej', '<p>Hej</p>',
                CAST(:d AS uuid), 'Faktura.pdf', 'application/pdf', :sha, CAST(CAST(:sent AS text) AS timestamptz),
                CAST(CAST(:failed AS text) AS timestamptz), '2033-12-31')
      """),
      {
        "c": self.company,
        "u": self.user,
        "i": invoice_id,
        "status": status,
        "d": document_id,
        "sha": "a" * 64,
        **stamps,
      },
    )

  async def documents(self) -> list[dict[str, Any]]:
    return await read_rows(self.session, "SELECT id, file_name, sha256_hash, upload_source FROM document_attachments WHERE company_id = :c", c=self.company)

  async def read(self, document_id: str, expected_sha256: str | None = None) -> HandoverDocument:
    return await read_archived_document(self.session, self.company, document_id, expected_sha256)

  async def resolve(self, invoice_id: UUID) -> HandoverDocument:
    return await resolve_handover_document(self.session, company_id=self.company, invoice_id=str(invoice_id), user_id=str(self.user))


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User, bucket: FakeBucket) -> World:
  return World(session, company, user.id, bucket)


async def refusal(awaitable: Awaitable[Any]) -> str:
  with pytest.raises(HandoverDocumentError) as caught:
    await awaitable
  return caught.value.code


class TestReadArchivedDocument:
  async def test_reads_the_archived_bytes_and_checks_them_against_the_recorded_hash(self, world: World) -> None:
    sent = await world.document(SENT)
    assert await world.read(sent, sha(SENT)) == HandoverDocument(sent, "Faktura 1042.pdf", sha(SENT), base64.b64encode(SENT).decode())

  async def test_refuses_bytes_that_no_longer_match_what_was_recorded_or_sent(self, world: World) -> None:
    sent = await world.document(SENT)
    world.bucket.objects[world.path(sent)] = StoredBlob(b"tampered", "application/pdf")
    assert await refusal(world.read(sent)) == "COLLECTION_DOCUMENT_CHANGED"
    world.bucket.objects[world.path(sent)] = StoredBlob(SENT, "application/pdf")
    assert await refusal(world.read(sent, "f" * 64)) == "COLLECTION_DOCUMENT_CHANGED"

  async def test_answers_unavailable_for_a_missing_row_or_object_and_too_large_past_the_contract_cap(self, world: World) -> None:
    assert await refusal(world.read(str(uuid4()))) == "COLLECTION_DOCUMENT_UNAVAILABLE"
    sent = await world.document(SENT)
    del world.bucket.objects[world.path(sent)]
    assert await refusal(world.read(sent)) == "COLLECTION_DOCUMENT_UNAVAILABLE"
    big = await world.document(b"\x01" * (-(-COLLECTIONS_MAX_DOCUMENT_CHARS // 4) * 3 + 3))
    assert await refusal(world.read(big)) == "COLLECTION_DOCUMENT_TOO_LARGE"


class TestResolveHandoverDocument:
  async def test_sends_the_copy_of_the_latest_successful_send_byte_for_byte(self, world: World, user: User, render_spy: RenderSpy) -> None:
    invoice = await insert_invoice(world.session, world.company, user.id, status="sent", invoice_number="1042")
    sent = await world.document(SENT)
    await world.delivery(invoice, await world.document(b"%PDF old"), "2026-08-01T09:00:00Z")
    await world.delivery(invoice, sent, "2026-08-02T09:00:00Z")
    await world.delivery(invoice, await world.document(b"%PDF failed"), "2026-08-03T09:00:00Z", status="failed")
    document = await world.resolve(invoice)
    assert (document.document_id, base64.b64decode(document.base64)) == (sent, SENT)
    assert (render_spy.calls, world.bucket.calls["upload"]) == ([], [])

  async def test_renders_and_archives_a_copy_once_when_the_invoice_has_no_archived_send(self, world: World, user: User, render_spy: RenderSpy) -> None:
    render_spy.buffer = RENDERED
    await world.session.execute(
      text("""
        INSERT INTO company_settings (company_id, user_id, company_name, bankgiro) VALUES (:c, :u, 'Test AB', '123-4567')
        ON CONFLICT (company_id) DO UPDATE SET company_name = EXCLUDED.company_name, bankgiro = EXCLUDED.bankgiro
      """),
      {"c": world.company, "u": user.id},
    )
    customer = await insert_customer(world.session, world.company, user.id, "Kund AB")
    invoice = await insert_invoice(world.session, world.company, user.id, status="overdue", invoice_number="1042", customer_id=customer)
    document = await world.resolve(invoice)
    [archived] = await world.documents()
    assert (document.document_id, document.sha256, document.filename) == (archived["id"], sha(RENDERED), archived["file_name"])
    assert (archived["sha256_hash"], archived["upload_source"], len(world.bucket.calls["upload"])) == (sha(RENDERED), "system", 1)
    # Rendered through the one entry point, as sent, from the stored company row.
    assert len(render_spy.calls) == 1
    props = render_spy.last
    assert (str(props.invoice["id"]), props.invoice["status"], props.company["company_name"]) == (str(invoice), "sent", "Test AB")
