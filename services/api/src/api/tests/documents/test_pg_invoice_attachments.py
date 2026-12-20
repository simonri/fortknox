"""Port of tests/pg/invoice-attachments.pg.test.ts (20261016224500, crm#1269): the files emailed with a customer invoice
after its PDF.

What must hold:
  - a draft's attachments can be added and removed; removing one leaves the document in the archive;
  - a link names an invoice and a document of its own company, never another company's document (the company scope for a
    member, the guard for everyone);
  - once the invoice is issued, or an email delivery of it went out, the links are fixed and the documents can no
    longer be deleted (BFL 7 kap retention), whoever asks;
  - deleting a draft takes its links with it, and deleting a document a draft holds takes the link with it;
  - the sandbox teardown window lets both go for a sandbox company.

Accounted's RLS is the company scope here (PLAN 4.1 step 4, 4.2). The role half of its write policies
(current_user_can_write()) is the route's require_write gate, so the viewer case goes through invoicing's route.
"""

import httpx
import pytest
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.documents import InvoiceAttachment
from api.models.user import User
from api.tests.documents.invoice_link_rows import (
  add_link,
  document_exists,
  insert_document,
  insert_invoice,
  link,
  link_count,
  linked_documents,
  remove_links,
  seed_member,
)
from api.tests.fixtures.pg import Seeded, insert_company_member, refused, seed_company, set_active_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

Link = InvoiceAttachment
KEPT_LINK = "retention: an issued or emailed invoice keeps the files"
KEPT_DOCUMENT = "retention: document was sent as an attachment"

DELETE_DOCUMENT = text("DELETE FROM document_attachments WHERE id = :id")
SEND = text("UPDATE invoices SET status = 'sent', invoice_number = 'F-' || left(id::text, 8) WHERE id = :id")


class TestInvoiceAttachments:
  async def test_a_member_attaches_to_and_detaches_from_a_draft_detaching_keeps_the_document(self, session: AsyncSession) -> None:
    s = await seed_member(session)
    invoice, document = await insert_invoice(session, s), await insert_document(session, s)

    async with company_scope(session, s.user_id, s.company_id):
      await add_link(session, Link, s.company_id, invoice, document)
      assert await linked_documents(session, Link, invoice) == [document]
      assert await remove_links(session, Link, invoice) == 1
    assert await link_count(session, Link, invoice) == 0
    assert await document_exists(session, document)

  async def test_never_links_a_document_of_another_company(self, session: AsyncSession) -> None:
    a, b = await seed_member(session), await seed_company(session)
    invoice = await insert_invoice(session, a)
    foreign_document, own_document = await insert_document(session, b), await insert_document(session, b)

    # The guard refuses it for any caller, the seeding path included.
    async with refused(session, "document/company mismatch"):
      await link(session, Link, a.company_id, invoice, foreign_document)
    # Nor can a row claim another company's invoice.
    async with refused(session, "invoice/company mismatch"):
      await link(session, Link, b.company_id, invoice, own_document)

  async def test_a_member_of_another_company_sees_and_changes_nothing(self, session: AsyncSession) -> None:
    owner, outsider = await seed_member(session), await seed_member(session)
    invoice, document = await insert_invoice(session, owner), await insert_document(session, owner)
    await link(session, Link, owner.company_id, invoice, document)

    for acting_for in (outsider.company_id, owner.company_id):
      async with company_scope(session, outsider.user_id, acting_for):
        assert await linked_documents(session, Link, invoice) == []
        assert await remove_links(session, Link, invoice) == 0
        with pytest.raises(CrossTenantWriteError):
          await add_link(session, Link, owner.company_id, invoice, document)
    assert await link_count(session, Link, invoice) == 1

  @pytest.mark.needs_stub("route:POST /api/invoices/[id]/attachments")
  async def test_a_viewer_cannot_attach(self, session: AsyncSession, client: httpx.AsyncClient, user: User) -> None:
    s = await seed_company(session)
    await insert_company_member(session, s.company_id, user.id, "viewer")
    await set_active_company(session, user.id, s.company_id)
    invoice, document = await insert_invoice(session, s), await insert_document(session, s)

    response = await client.post(f"/invoices/{invoice}/attachments", json={"document_ids": [str(document)]})

    assert response.status_code == 403, response.text
    assert await link_count(session, Link, invoice) == 0

  async def test_an_issued_invoice_keeps_its_attachments_and_their_documents_retention(self, session: AsyncSession) -> None:
    s = await seed_member(session)
    invoice = await insert_invoice(session, s)
    document, later_document = await insert_document(session, s), await insert_document(session, s)
    await link(session, Link, s.company_id, invoice, document)
    await session.execute(SEND, {"id": invoice})

    async with refused(session, KEPT_LINK):
      await session.execute(text("DELETE FROM invoice_attachments WHERE invoice_id = :i"), {"i": invoice})
    async with refused(session, KEPT_DOCUMENT):
      await session.execute(DELETE_DOCUMENT, {"id": document})
    async with refused(session, "fixed once the invoice is issued"):
      await link(session, Link, s.company_id, invoice, later_document)
    async with refused(session, "never rewritten"):
      await session.execute(text("UPDATE invoice_attachments SET created_at = now() WHERE invoice_id = :i"), {"i": invoice})

    assert await link_count(session, Link, invoice) == 1
    assert await document_exists(session, document)

  async def test_a_draft_already_emailed_once_keeps_them_too(self, session: AsyncSession) -> None:
    s = await seed_member(session)
    invoice = await insert_invoice(session, s)
    document, pdf = await insert_document(session, s), await insert_document(session, s)
    await link(session, Link, s.company_id, invoice, document)
    await session.execute(
      text("""
        INSERT INTO invoice_deliveries
          (company_id, user_id, invoice_id, channel, status, to_addresses, subject, body_text, body_html,
           document_attachment_id, attachment_filename, attachment_content_type, attachment_sha256, sent_at)
        VALUES (:c, :u, :i, 'email', 'sent', ARRAY['kund@example.com'], 'Faktura', 'text', '<p>html</p>',
                :pdf, 'faktura.pdf', 'application/pdf', :sha, now())
      """),
      {"c": s.company_id, "u": s.user_id, "i": invoice, "pdf": pdf, "sha": pdf.hex.ljust(64, "0")},
    )

    async with refused(session, KEPT_DOCUMENT):
      await session.execute(DELETE_DOCUMENT, {"id": document})
    assert await link_count(session, Link, invoice) == 1

  async def test_deleting_a_draft_takes_its_links_with_it_deleting_a_draft_held_document_takes_its_link(self, session: AsyncSession) -> None:
    s = await seed_member(session)
    invoice = await insert_invoice(session, s)
    kept, removed = await insert_document(session, s), await insert_document(session, s)
    await link(session, Link, s.company_id, invoice, kept)
    await link(session, Link, s.company_id, invoice, removed)

    await session.execute(DELETE_DOCUMENT, {"id": removed})
    assert await link_count(session, Link, invoice) == 1

    await session.execute(text("DELETE FROM invoices WHERE id = :id"), {"id": invoice})
    assert await link_count(session, Link, invoice) == 0
    assert await document_exists(session, kept)

  async def test_the_sandbox_teardown_window_releases_both_for_a_sandbox_company_only(self, session: AsyncSession) -> None:
    sandbox, real = await seed_member(session), await seed_member(session)
    await session.execute(
      text("INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, true)"), {"u": sandbox.user_id, "c": sandbox.company_id}
    )

    async def seed_sent(s: Seeded) -> dict[str, object]:
      invoice, document = await insert_invoice(session, s), await insert_document(session, s)
      await link(session, Link, s.company_id, invoice, document)
      await session.execute(SEND, {"id": invoice})
      return {"id": document}

    sandbox_document, real_document = await seed_sent(sandbox), await seed_sent(real)
    # Outside the window the sandbox company's document is held too.
    async with refused(session, KEPT_DOCUMENT):
      await session.execute(DELETE_DOCUMENT, sandbox_document)

    window = await session.begin_nested()
    await session.execute(text("SELECT set_config('gnubok.sandbox_cleanup', 'true', true)"))
    assert (await session.execute(DELETE_DOCUMENT, sandbox_document)).rowcount == 1  # type: ignore[attr-defined]
    async with refused(session, KEPT_DOCUMENT):
      await session.execute(DELETE_DOCUMENT, real_document)
    await window.rollback()
