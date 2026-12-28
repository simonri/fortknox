"""Ports of src/lib/invoices/__tests__/archived-invoice-pdf.test.ts (5) and
src/app/api/invoices/[id]/archived-pdf/__tests__/route.test.ts (7), over real delivery rows and an in-memory archive."""

from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import structlog
from api.auth import company_scoped_client
from api.invoices.archived_invoice_pdf import ArchivedInvoicePdf, load_archived_invoice_pdf
from api.models.user import User
from api.tests.fixtures.pg import as_user, insert_user
from api.tests.invoicing.conftest import insert_invoice, set_role
from api.tests.invoicing.invoice_file_rows import SENT_AT, Archive, archive, insert_delivery, insert_file
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

__all__ = ["archive"]

pytestmark = pytest.mark.asyncio

log = structlog.get_logger("test")


async def sent_invoice(session: AsyncSession, company: UUID, user: User) -> UUID:
  return await insert_invoice(session, company, user.id, status="sent", invoice_number="2026-0042")


class TestLoadArchivedInvoicePdf:
  async def test_reads_the_delivery_history_as_the_persons_own_session_by_default(
    self, session: AsyncSession, company: UUID, user: User, archive: Archive
  ) -> None:
    invoice = await sent_invoice(session, company, user)
    delivery = await insert_delivery(session, company, user.id, invoice, await insert_file(session, company, user.id, "stored.pdf", archive=archive))
    async with as_user(session, user.id, company):
      result = await load_archived_invoice_pdf(session, company, invoice, log)
    assert isinstance(result, ArchivedInvoicePdf)
    assert (result.filename, result.delivery_id, result.content) == ("Faktura-2026-0042.pdf", str(delivery), b"%PDF-1.7")

  async def test_reads_it_as_the_service_for_the_named_member_when_asked(self, session: AsyncSession, company: UUID, user: User, archive: Archive) -> None:
    invoice = await sent_invoice(session, company, user)
    await insert_delivery(session, company, user.id, invoice, await insert_file(session, company, user.id, archive=archive))
    result = await load_archived_invoice_pdf(session, company, invoice, log, service_actor_user_id=user.id)
    assert isinstance(result, ArchivedInvoicePdf)
    assert result.filename == "Faktura-2026-0042.pdf"

  async def test_answers_unavailable_when_the_reader_refuses_and_no_copy_when_nothing_was_emailed(
    self, session: AsyncSession, company: UUID, user: User, archive: Archive
  ) -> None:
    invoice = await sent_invoice(session, company, user)
    outsider = await insert_user(session)
    assert await load_archived_invoice_pdf(session, company, invoice, log, service_actor_user_id=outsider) == "INVOICE_RESEND_ARCHIVE_UNAVAILABLE"
    assert await load_archived_invoice_pdf(session, company, invoice, log, service_actor_user_id=user.id) == "INVOICE_RESEND_NO_ARCHIVED_COPY"

  async def test_reads_the_file_of_a_named_delivery_and_finds_no_copy_for_one_not_in_its_history_or_without_a_file(
    self, session: AsyncSession, company: UUID, user: User, archive: Archive
  ) -> None:
    invoice = await sent_invoice(session, company, user)
    other_invoice = await insert_invoice(session, company, user.id, status="sent", invoice_number="2026-0043")
    older_file = await insert_file(session, company, user.id, archive=archive, content=b"first")
    older = await insert_delivery(session, company, user.id, invoice, older_file, filename="Faktura-first.pdf", sent_at=SENT_AT - timedelta(days=30))
    await insert_delivery(session, company, user.id, invoice, await insert_file(session, company, user.id, archive=archive, content=b"second"))
    marked = await insert_delivery(session, company, user.id, invoice, status="marked_sent", sent_at=SENT_AT + timedelta(days=1))
    foreign = await insert_delivery(session, company, user.id, other_invoice, await insert_file(session, company, user.id, archive=archive, content=b"third"))

    async with as_user(session, user.id, company):
      named = await load_archived_invoice_pdf(session, company, invoice, log, delivery_id=str(older))
      others = [await load_archived_invoice_pdf(session, company, invoice, log, delivery_id=str(d)) for d in (marked, foreign, uuid4())]
    assert isinstance(named, ArchivedInvoicePdf)
    assert (named.filename, named.delivery_id, named.document_id, named.content) == ("Faktura-first.pdf", str(older), str(older_file), b"first")
    assert others == ["INVOICE_RESEND_NO_ARCHIVED_COPY"] * 3

  async def test_refuses_a_file_that_does_not_match_its_stored_checksum(self, session: AsyncSession, company: UUID, user: User, archive: Archive) -> None:
    invoice = await sent_invoice(session, company, user)
    await insert_delivery(session, company, user.id, invoice, await insert_file(session, company, user.id, archive=archive))
    archive.files = dict.fromkeys(archive.files, b"tampered")
    with capture_logs() as logs:
      result = await load_archived_invoice_pdf(session, company, invoice, structlog.get_logger("checksum"), service_actor_user_id=user.id)
    assert result == "INVOICE_RESEND_ARCHIVE_UNAVAILABLE"
    assert [entry["event"] for entry in logs] == ["archived invoice PDF: does not match its stored checksum"]


class TestArchivedPdfRoute:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, company: UUID, user: User, archive: Archive) -> None:
    invoice = await sent_invoice(session, company, user)
    assert (await anonymous(app, "GET", f"/invoices/{invoice}/archived-pdf")).status_code == 401
    assert archive.reads == []

  async def test_returns_400_for_an_invoice_id_or_a_delivery_id_that_is_not_a_uuid(self, client: httpx.AsyncClient, company: UUID) -> None:
    bad_invoice = await client.get("/invoices/not-a-uuid/archived-pdf")
    assert (bad_invoice.status_code, bad_invoice.json()["error"]["details"]["field"]) == (400, "id")
    bad_delivery = await client.get(f"/invoices/{uuid4()}/archived-pdf", params={"delivery": "../../other"})
    assert (bad_delivery.status_code, bad_delivery.json()["error"]["details"]["field"]) == (400, "delivery")

  async def test_returns_404_for_an_invoice_outside_the_active_company_before_any_file_is_looked_for(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, archive: Archive
  ) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    invoice = await sent_invoice(session, other, user)
    delivery = await insert_delivery(session, other, user.id, invoice, await insert_file(session, other, user.id, archive=archive))
    res = await client.get(f"/invoices/{invoice}/archived-pdf", params={"delivery": str(delivery)})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "INVOICE_NOT_FOUND")
    assert archive.reads == []

  async def test_serves_the_archived_pdf_of_the_named_delivery_inline(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, archive: Archive
  ) -> None:
    invoice = await sent_invoice(session, company, user)
    older = await insert_delivery(
      session,
      company,
      user.id,
      invoice,
      await insert_file(session, company, user.id, archive=archive, content=b"%PDF-older"),
      sent_at=SENT_AT - timedelta(days=1),
    )
    await insert_delivery(session, company, user.id, invoice, await insert_file(session, company, user.id, archive=archive, content=b"%PDF-latest"))

    res = await client.get(f"/invoices/{invoice}/archived-pdf", params={"delivery": str(older)})

    assert res.status_code == 200
    assert res.headers["content-type"] == "application/pdf"
    assert "inline" in res.headers["content-disposition"]
    assert "Faktura-2026-0042.pdf" in res.headers["content-disposition"]
    assert res.headers["cache-control"] == "private, no-store"
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.content == b"%PDF-older"

  async def test_without_a_delivery_serves_the_latest_emailed_copy(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, archive: Archive
  ) -> None:
    invoice = await sent_invoice(session, company, user)
    for days, content in ((2, b"%PDF-first"), (0, b"%PDF-latest")):
      document = await insert_file(session, company, user.id, archive=archive, content=content)
      await insert_delivery(session, company, user.id, invoice, document, sent_at=SENT_AT - timedelta(days=days))
    res = await client.get(f"/invoices/{invoice}/archived-pdf")
    assert (res.status_code, res.content) == (200, b"%PDF-latest")

  async def test_for_the_invoicing_only_role_reads_the_sent_copy_and_nothing_of_another_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, archive: Archive, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Accounted: 'reads through the company-scoped client, for the signed-in member by name'. The scoped session is auth's
    # stub (faked here with the request's own); the read for a named member is TestLoadArchivedInvoicePdf's case.
    scopes: list[Any] = []
    monkeypatch.setattr(company_scoped_client, "create_company_scoped_session", lambda scope, _log=None: scopes.append(scope) or session)
    invoice = await sent_invoice(session, company, user)
    other = await insert_invoice(session, company, user.id, status="sent", invoice_number="2026-0043")
    delivery = await insert_delivery(session, company, user.id, invoice, await insert_file(session, company, user.id, archive=archive))
    await set_role(session, company, user.id, "invoicer")

    res = await client.get(f"/invoices/{invoice}/archived-pdf", params={"delivery": str(delivery)})
    assert (res.status_code, res.content) == (200, b"%PDF-1.7")
    assert scopes == [{"company_id": str(company), "user_id": str(user.id)}]
    assert (await client.get(f"/invoices/{other}/archived-pdf", params={"delivery": str(delivery)})).status_code == 404

  async def test_answers_404_when_the_delivery_kept_no_file_and_503_when_the_file_cannot_be_read(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, archive: Archive
  ) -> None:
    invoice = await sent_invoice(session, company, user)
    marked = await insert_delivery(session, company, user.id, invoice, status="marked_sent")
    delivery = await insert_delivery(session, company, user.id, invoice, await insert_file(session, company, user.id))
    none = await client.get(f"/invoices/{invoice}/archived-pdf", params={"delivery": str(marked)})
    assert none.status_code == 404
    assert "ingen sparad kopia" in none.text

    unreadable = await client.get(f"/invoices/{invoice}/archived-pdf", params={"delivery": str(delivery)})
    assert unreadable.status_code == 503
    assert "e-post" not in unreadable.text
