"""Ports of src/lib/invoices/__tests__/invoice-attachments.test.ts (20) and the route tests of
src/app/api/invoices/[id]/attachments (10) and attachments/[documentId] (5), over real rows: what the TS queued as a
database refusal is the guard trigger's own."""

from uuid import UUID, uuid4

import httpx
import pytest
from api.invoices.invoice_attachment_limits import MAX_INVOICE_ATTACHMENTS, MAX_INVOICE_ATTACHMENTS_TOTAL_BYTES
from api.invoices.invoice_attachments import link_invoice_attachments, list_invoice_attachments, load_invoice_email_attachments, unlink_invoice_attachment
from api.models.user import User
from api.tests.documents.invoice_link_rows import document_exists
from api.tests.invoicing.conftest import insert_invoice
from api.tests.invoicing.invoice_file_rows import Archive, archive, insert_delivery, insert_file, link, linked
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["archive"]

pytestmark = pytest.mark.asyncio

TABLE = "invoice_attachments"
MB = 1024 * 1024


async def draft(session: AsyncSession, company: UUID, user: User) -> UUID:
  return await insert_invoice(session, company, user.id)


async def emailed_draft_with_file(session: AsyncSession, company: UUID, user: User) -> tuple[UUID, UUID]:
  """A draft with one attachment that was emailed before (the database freezes its links)."""
  invoice, document = await draft(session, company, user), await insert_file(session, company, user.id)
  await link(session, TABLE, company, invoice, document)
  await insert_delivery(session, company, user.id, invoice, await insert_file(session, company, user.id))
  return invoice, document


class TestLinkInvoiceAttachments:
  async def test_answers_404_for_an_invoice_outside_the_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    foreign = await draft(session, other, user)
    document = await insert_file(session, company, user.id)
    for invoice in (foreign, uuid4()):
      assert await link_invoice_attachments(session, company, invoice, [str(document)]) == "INVOICE_NOT_FOUND"

  async def test_refuses_to_change_the_attachments_of_a_sent_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await insert_invoice(session, company, user.id, status="sent", invoice_number="F1")
    document = await insert_file(session, company, user.id)
    assert await link_invoice_attachments(session, company, invoice, [str(document)]) == "INVOICE_ATTACHMENTS_FIXED"
    assert await linked(session, TABLE, invoice) == []

  async def test_answers_a_document_of_another_company_exactly_like_a_missing_one(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await draft(session, company, user)
    other = await make_company(session, user, name="Other AB", active=False)
    for document in (await insert_file(session, other, user.id), uuid4()):
      assert await link_invoice_attachments(session, company, invoice, [str(document)]) == "INVOICE_ATTACHMENT_DOCUMENT_NOT_FOUND"
    assert await linked(session, TABLE, invoice) == []

  async def test_refuses_a_malformed_id_before_the_invoice_is_looked_up(self, session: AsyncSession, company: UUID) -> None:
    assert await link_invoice_attachments(session, company, uuid4(), ["not-a-uuid"]) == "INVOICE_ATTACHMENT_DOCUMENT_NOT_FOUND"

  async def test_refuses_a_superseded_document_version(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await draft(session, company, user)
    old = await insert_file(session, company, user.id, current=False)
    assert await link_invoice_attachments(session, company, invoice, [str(old)]) == "INVOICE_ATTACHMENT_DOCUMENT_NOT_FOUND"

  async def test_refuses_a_set_over_the_size_limit_counting_what_is_already_attached(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await draft(session, company, user)
    a, b = await insert_file(session, company, user.id, size=20 * MB), await insert_file(session, company, user.id, size=6 * MB)
    await link(session, TABLE, company, invoice, a)
    assert await link_invoice_attachments(session, company, invoice, [str(b)]) == "INVOICE_ATTACHMENTS_TOO_LARGE"
    assert await linked(session, TABLE, invoice) == [a]

  async def test_refuses_more_files_than_the_limit(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await draft(session, company, user)
    for i in range(MAX_INVOICE_ATTACHMENTS):
      await link(session, TABLE, company, invoice, await insert_file(session, company, user.id, f"{i}.pdf"))
    extra = await insert_file(session, company, user.id)
    assert await link_invoice_attachments(session, company, invoice, [str(extra)]) == "INVOICE_ATTACHMENTS_TOO_MANY"

  async def test_attaches_new_documents_in_order_and_answers_the_whole_set(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await draft(session, company, user)
    a, b, c = [await insert_file(session, company, user.id, f"{n}.pdf") for n in "abc"]
    await link(session, TABLE, company, invoice, a)
    # `a` is already attached: asked again, it is left as it is.
    result = await link_invoice_attachments(session, company, invoice, [str(a), str(c), str(b), str(c)])
    assert not isinstance(result, str)
    assert [r["document_id"] for r in result] == [str(a), str(c), str(b)]
    assert await linked(session, TABLE, invoice) == [a, c, b]

  async def test_checks_without_writing_on_a_dry_run(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await draft(session, company, user)
    document = await insert_file(session, company, user.id, "a.pdf")
    result = await link_invoice_attachments(session, company, invoice, [str(document)], dry_run=True)
    assert not isinstance(result, str)
    assert [r["file_name"] for r in result] == ["a.pdf"]
    assert await linked(session, TABLE, invoice) == []

  async def test_maps_the_database_freeze_of_a_draft_that_was_already_emailed(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, document = await emailed_draft_with_file(session, company, user)
    late = await insert_file(session, company, user.id)
    assert await link_invoice_attachments(session, company, invoice, [str(late)]) == "INVOICE_ATTACHMENTS_FIXED"
    assert await linked(session, TABLE, invoice) == [document]

  async def test_with_nothing_asked_for_lists_the_set_whatever_the_invoice_state(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await draft(session, company, user)
    await link(session, TABLE, company, invoice, await insert_file(session, company, user.id, "a.pdf"))
    await session.execute(text("UPDATE invoices SET status = 'sent', invoice_number = 'F9' WHERE id = :i"), {"i": invoice})
    result = await link_invoice_attachments(session, company, invoice, [])
    assert not isinstance(result, str)
    assert [r["file_name"] for r in result] == ["a.pdf"]


class TestUnlinkInvoiceAttachment:
  async def test_takes_a_file_off_a_draft_only_the_link_goes(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, document = await draft(session, company, user), await insert_file(session, company, user.id)
    await link(session, TABLE, company, invoice, document)
    assert await unlink_invoice_attachment(session, company, invoice, document) is None
    assert await linked(session, TABLE, invoice) == []
    assert await document_exists(session, document)

  async def test_refuses_once_the_invoice_is_sent(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, document = await draft(session, company, user), await insert_file(session, company, user.id)
    await link(session, TABLE, company, invoice, document)
    await session.execute(text("UPDATE invoices SET status = 'paid', invoice_number = 'F9' WHERE id = :i"), {"i": invoice})
    assert await unlink_invoice_attachment(session, company, invoice, document) == "INVOICE_ATTACHMENTS_FIXED"
    assert await linked(session, TABLE, invoice) == [document]

  async def test_maps_the_database_retention_refusal(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, document = await emailed_draft_with_file(session, company, user)
    assert await unlink_invoice_attachment(session, company, invoice, document) == "INVOICE_ATTACHMENTS_FIXED"
    assert await linked(session, TABLE, invoice) == [document]

  async def test_answers_404_for_a_file_that_is_not_attached(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, document = await draft(session, company, user), await insert_file(session, company, user.id)
    assert await unlink_invoice_attachment(session, company, invoice, document) == "INVOICE_ATTACHMENT_NOT_FOUND"


class TestLoadInvoiceEmailAttachments:
  async def test_is_empty_and_reads_nothing_from_storage_for_an_invoice_without_files(
    self, session: AsyncSession, company: UUID, user: User, archive: Archive
  ) -> None:
    assert await load_invoice_email_attachments(session, company, await draft(session, company, user)) == []
    assert archive.reads == []

  async def test_reads_every_file_in_order_with_its_original_name(self, session: AsyncSession, company: UUID, user: User, archive: Archive) -> None:
    invoice = await draft(session, company, user)
    for name, mime, content in (("tidrapport juli.pdf", "application/pdf", b"%PDF-1.7"), ("kvitto.jpg", "image/jpeg", b"jpeg")):
      await link(session, TABLE, company, invoice, await insert_file(session, company, user.id, name, archive=archive, content=content, mime_type=mime))
    files = await load_invoice_email_attachments(session, company, invoice)
    assert not isinstance(files, str)
    assert [(f.filename, f.content_type, f.content) for f in files] == [
      ("tidrapport juli.pdf", "application/pdf", b"%PDF-1.7"),
      ("kvitto.jpg", "image/jpeg", b"jpeg"),
    ]

  async def test_stops_the_send_when_a_file_cannot_be_read(self, session: AsyncSession, company: UUID, user: User, archive: Archive) -> None:
    invoice = await draft(session, company, user)
    await link(session, TABLE, company, invoice, await insert_file(session, company, user.id))
    assert await load_invoice_email_attachments(session, company, invoice) == "INVOICE_ATTACHMENT_LOAD_FAILED"

  async def test_refuses_by_stored_size_before_reading_anything(self, session: AsyncSession, company: UUID, user: User, archive: Archive) -> None:
    invoice = await draft(session, company, user)
    size = MAX_INVOICE_ATTACHMENTS_TOTAL_BYTES + 1
    await link(session, TABLE, company, invoice, await insert_file(session, company, user.id, archive=archive, size=size))
    assert await load_invoice_email_attachments(session, company, invoice) == "INVOICE_ATTACHMENTS_TOO_LARGE"
    assert archive.reads == []

  async def test_refuses_by_the_bytes_actually_read_when_the_metadata_understates_them(
    self, session: AsyncSession, company: UUID, user: User, archive: Archive
  ) -> None:
    invoice = await draft(session, company, user)
    content = bytes(MAX_INVOICE_ATTACHMENTS_TOTAL_BYTES + 1)
    await link(session, TABLE, company, invoice, await insert_file(session, company, user.id, archive=archive, content=content, size=10))
    assert await load_invoice_email_attachments(session, company, invoice) == "INVOICE_ATTACHMENTS_TOO_LARGE"


class TestAttachmentsRouteGet:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", f"/invoices/{uuid4()}/attachments")).status_code == 401

  async def test_returns_400_for_a_malformed_invoice_id(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/invoices/nope/attachments")).status_code == 400

  async def test_returns_404_for_an_invoice_outside_the_active_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    invoice = await draft(session, other, user)
    await link(session, TABLE, other, invoice, await insert_file(session, other, user.id))
    res = await client.get(f"/invoices/{invoice}/attachments")
    assert (res.status_code, res.json()["error"]["code"]) == (404, "INVOICE_NOT_FOUND")

  async def test_lists_the_invoice_attachments(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, document = await draft(session, company, user), await insert_file(session, company, user.id, size=1234)
    await link(session, TABLE, company, invoice, document)
    created = (await list_invoice_attachments(session, company, invoice))[0]["created_at"]
    res = await client.get(f"/invoices/{invoice}/attachments")
    assert res.status_code == 200
    assert res.json() == {
      "data": [{"document_id": str(document), "file_name": "tidrapport.pdf", "mime_type": "application/pdf", "file_size_bytes": 1234, "created_at": created}]
    }


class TestAttachmentsRoutePost:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await draft(session, company, user)
    assert (await anonymous(app, "POST", f"/invoices/{invoice}/attachments")).status_code == 401
    assert await linked(session, TABLE, invoice) == []

  @pytest.mark.parametrize("body", [{}, {"document_ids": []}, {"document_ids": ["not-a-uuid"]}])
  async def test_returns_400_when_document_ids_is_missing_or_malformed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, body: dict[str, object]
  ) -> None:
    invoice = await draft(session, company, user)
    res = await client.post(f"/invoices/{invoice}/attachments", json=body)
    assert res.status_code == 400

  async def test_returns_404_for_a_document_of_another_company(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await draft(session, company, user)
    other = await make_company(session, user, name="Other AB", active=False)
    foreign = await insert_file(session, other, user.id)
    res = await client.post(f"/invoices/{invoice}/attachments", json={"document_ids": [str(foreign)]})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "INVOICE_ATTACHMENT_DOCUMENT_NOT_FOUND"
    assert res.json()["error"]["message"] == "Underlaget hittades inte i företagets arkiv."

  async def test_returns_409_once_the_invoice_is_sent(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await insert_invoice(session, company, user.id, status="sent", invoice_number="F1")
    document = await insert_file(session, company, user.id)
    assert (await client.post(f"/invoices/{invoice}/attachments", json={"document_ids": [str(document)]})).status_code == 409

  async def test_returns_400_when_the_files_would_exceed_the_size_limit(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    invoice = await draft(session, company, user)
    document = await insert_file(session, company, user.id, size=MAX_INVOICE_ATTACHMENTS_TOTAL_BYTES + 1)
    res = await client.post(f"/invoices/{invoice}/attachments", json={"document_ids": [str(document)]})
    assert (res.status_code, res.json()["error"]["code"]) == (400, "INVOICE_ATTACHMENTS_TOO_LARGE")

  async def test_attaches_the_documents_and_answers_the_whole_set(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await draft(session, company, user)
    documents = [await insert_file(session, company, user.id, name) for name in ("a.pdf", "b.pdf")]
    res = await client.post(f"/invoices/{invoice}/attachments", json={"document_ids": [str(d) for d in documents]})
    assert res.status_code == 200
    assert [a["file_name"] for a in res.json()["data"]] == ["a.pdf", "b.pdf"]
    assert await linked(session, TABLE, invoice) == documents


class TestAttachmentRouteDelete:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, document = await draft(session, company, user), await insert_file(session, company, user.id)
    await link(session, TABLE, company, invoice, document)
    assert (await anonymous(app, "DELETE", f"/invoices/{invoice}/attachments/{document}")).status_code == 401
    assert await linked(session, TABLE, invoice) == [document]

  async def test_returns_400_for_malformed_ids(self, client: httpx.AsyncClient, company: UUID) -> None:
    for path in (f"{uuid4()}/attachments/nope", f"nope/attachments/{uuid4()}"):
      assert (await client.delete(f"/invoices/{path}")).status_code == 400

  async def test_returns_404_for_a_file_that_is_not_attached(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    res = await client.delete(f"/invoices/{await draft(session, company, user)}/attachments/{uuid4()}")
    assert (res.status_code, res.json()["error"]["code"]) == (404, "INVOICE_ATTACHMENT_NOT_FOUND")

  async def test_returns_409_with_the_swedish_retention_sentence_once_the_invoice_is_sent(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    invoice = await insert_invoice(session, company, user.id, status="sent", invoice_number="F1")
    res = await client.delete(f"/invoices/{invoice}/attachments/{uuid4()}")
    assert (res.status_code, res.json()["error"]["code"]) == (409, "INVOICE_ATTACHMENTS_FIXED")
    assert "bokföringslagen" in res.json()["error"]["message"]

  async def test_takes_the_file_off_a_draft(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, document = await draft(session, company, user), await insert_file(session, company, user.id)
    await link(session, TABLE, company, invoice, document)
    res = await client.delete(f"/invoices/{invoice}/attachments/{document}")
    assert (res.status_code, res.json()) == (200, {"data": {"document_id": str(document), "removed": True}})
    assert await linked(session, TABLE, invoice) == []
