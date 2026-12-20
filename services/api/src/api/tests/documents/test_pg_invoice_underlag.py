"""Port of tests/pg/invoice-underlag.pg.test.ts (20261108073541, accounted#42): the archived documents a customer
invoice rests on.

What must hold:
  - a member links and unlinks underlag in any state of the invoice, a sent one included; unlinking leaves the document
    in the archive;
  - a link is a reference: a document on a posted verifikat (a supplier invoice's) is linked as it is and keeps its own
    journal_entry_id;
  - a link names an invoice and a document of its own company, never another company's (the company scope for a member,
    the guard for every caller, the v1 and MCP doors included);
  - a viewer and a member of another company change nothing;
  - a link is never rewritten;
  - deleting a draft or an unlinked document takes the link with it.

Accounted's RLS is the company scope here (PLAN 4.1 step 4, 4.2). The role half of its write policies
(current_user_can_write()) is the route's require_write gate, so the viewer's writes go through invoicing's routes.
"""

from datetime import date

import httpx
import pytest
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.documents import InvoiceUnderlag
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
from api.tests.fixtures.pg import insert_company_member, insert_posted_journal_entry, insert_user, refused, scalar, seed_company, set_active_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

Link = InvoiceUnderlag


class TestInvoiceUnderlag:
  async def test_a_member_links_and_unlinks_underlag_on_a_sent_invoice_unlinking_keeps_the_document(self, session: AsyncSession) -> None:
    s = await seed_member(session)
    invoice, document = await insert_invoice(session, s, "sent"), await insert_document(session, s)

    async with company_scope(session, s.user_id, s.company_id):
      await add_link(session, Link, s.company_id, invoice, document)
      assert await linked_documents(session, Link, invoice) == [document]
      assert await remove_links(session, Link, invoice) == 1
    assert await link_count(session, Link, invoice) == 0
    assert await document_exists(session, document)

  async def test_links_a_document_on_a_posted_verifikat_as_a_reference_its_own_verifikat_link_stays(self, session: AsyncSession) -> None:
    s = await seed_member(session)
    entry = await insert_posted_journal_entry(session, s, voucher_number=1, entry_date=date(2026, 5, 20))
    supplier_document = await insert_document(session, s, entry)
    first, second = await insert_invoice(session, s, "sent"), await insert_invoice(session, s, "paid")

    async with company_scope(session, s.user_id, s.company_id):
      # One wholesaler invoice can back two customer invoices.
      for invoice in (first, second):
        await add_link(session, Link, s.company_id, invoice, supplier_document)
      assert await remove_links(session, Link, first) == 1
      links = await session.execute(select(Link.invoice_id).where(Link.document_id == supplier_document))
      assert list(links.scalars()) == [second]
    assert await scalar(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :d", d=supplier_document) == entry

  async def test_never_links_across_companies_whoever_writes(self, session: AsyncSession) -> None:
    a, b = await seed_member(session), await seed_company(session)
    invoice = await insert_invoice(session, a)
    foreign_document, own_document = await insert_document(session, b), await insert_document(session, b)

    # The guard refuses it for any caller, the service-role doors included.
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

  async def test_a_viewer_reads(self, session: AsyncSession) -> None:
    """The read half of "a viewer reads but cannot link or unlink"; the write half is below."""
    s = await seed_member(session)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")
    invoice, linked = await insert_invoice(session, s), await insert_document(session, s)
    await link(session, Link, s.company_id, invoice, linked)

    async with company_scope(session, viewer, s.company_id):
      assert await linked_documents(session, Link, invoice) == [linked]

  @pytest.mark.needs_stub("route:POST /api/invoices/[id]/underlag")
  async def test_a_viewer_cannot_link_or_unlink(self, session: AsyncSession, client: httpx.AsyncClient, user: User) -> None:
    s = await seed_company(session)
    await insert_company_member(session, s.company_id, user.id, "viewer")
    await set_active_company(session, user.id, s.company_id)
    invoice = await insert_invoice(session, s)
    linked, other = await insert_document(session, s), await insert_document(session, s)
    await link(session, Link, s.company_id, invoice, linked)

    unlinking = await client.delete(f"/invoices/{invoice}/underlag/{linked}")
    linking = await client.post(f"/invoices/{invoice}/underlag", json={"document_ids": [str(other)]})

    assert (unlinking.status_code, linking.status_code) == (403, 403)
    assert await link_count(session, Link, invoice) == 1

  async def test_a_link_is_never_rewritten_and_never_doubled(self, session: AsyncSession) -> None:
    s = await seed_member(session)
    invoice, document = await insert_invoice(session, s), await insert_document(session, s)
    await link(session, Link, s.company_id, invoice, document)

    async with refused(session, "never rewritten"):
      await session.execute(text("UPDATE invoice_underlag SET created_at = now() WHERE invoice_id = :i"), {"i": invoice})
    async with refused(session, "invoice_underlag_invoice_document_key"):
      await link(session, Link, s.company_id, invoice, document)
    assert await link_count(session, Link, invoice) == 1

  async def test_deleting_a_draft_or_an_unlinked_document_takes_the_link_with_it(self, session: AsyncSession) -> None:
    s = await seed_member(session)
    invoice = await insert_invoice(session, s)
    kept, removed = await insert_document(session, s), await insert_document(session, s)
    await link(session, Link, s.company_id, invoice, kept)
    await link(session, Link, s.company_id, invoice, removed)

    await session.execute(text("DELETE FROM document_attachments WHERE id = :d"), {"d": removed})
    assert await link_count(session, Link, invoice) == 1

    await session.execute(text("DELETE FROM invoices WHERE id = :i"), {"i": invoice})
    assert await link_count(session, Link, invoice) == 0
    assert await document_exists(session, kept)
