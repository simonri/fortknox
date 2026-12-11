"""Ports of tests/pg/document-classifications.pg.test.ts and tests/pg/document-pages.pg.test.ts (arkiv phases 1-2).

Classifications: one current per document, admission defaults to admitted, admission_state is held | admitted.
Pages: search_document_pages (api.documents.repository's port) answers Swedish full-text queries for one company.

Accounted's RLS read policies are the company scope here (PLAN 4.1 step 4, 4.2): a member reads through
`company_scope`, a stranger sees nothing. The write denials ("members cannot write", "service role only") were RLS
with no write policy; Fortknox has no member write path to either table (api.documents.classify and
api.documents.read.store write them), so those halves are not ported. "Answers nothing for another company, even with
the company id in hand": the port has no caller-supplied company, GET /documents/search searches the active company
only, and that is what is asserted.
"""

from uuid import UUID, uuid4

import httpx
import pytest
from api.companies.scoping import company_scope
from api.documents.repository import search_document_pages
from api.models.documents import DocumentClassification, DocumentLink, DocumentPage
from api.tests.fixtures.pg import Seeded, insert_user, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_document(session: AsyncSession, s: Seeded, file_name: str) -> UUID:
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments
        (id, user_id, company_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source)
      VALUES (:id, :u, :c, :name, 'application/pdf', 1024, :path, :sha, 'file_upload')
    """),
    {
      "id": document_id,
      "u": s.user_id,
      "c": s.company_id,
      "name": file_name,
      "path": f"documents/{s.company_id}/{file_name}",
      "sha": uuid4().hex.ljust(64, "0"),
    },
  )
  return document_id


async def insert_classification(session: AsyncSession, s: Seeded, document_id: UUID, doc_type: str, confidence: float, relevance: str) -> None:
  await session.execute(
    text("""
      INSERT INTO document_classifications (company_id, document_id, doc_type, confidence, relevance, decided_by)
      VALUES (:c, :d, :t, :conf, :rel, 'model')
    """),
    {"c": s.company_id, "d": document_id, "t": doc_type, "conf": confidence, "rel": relevance},
  )


async def insert_page(session: AsyncSession, s: Seeded, document_id: UUID, page_no: int, page_text: str) -> None:
  await session.execute(
    text("""
      INSERT INTO document_pages (company_id, document_id, page_no, text, reader, has_text_layer)
      VALUES (:c, :d, :n, :t, 'pdf_text', true)
    """),
    {"c": s.company_id, "d": document_id, "n": page_no, "t": page_text},
  )


class TestDocumentClassifications:
  async def _seed(self, session: AsyncSession) -> tuple[Seeded, UUID]:
    s = await seed_company(session)
    document_id = await insert_document(session, s, "skannat.pdf")
    await insert_classification(session, s, document_id, "receipt", 0.9, "relevant")
    return s, document_id

  async def test_defaults_an_existing_document_to_admitted(self, session: AsyncSession) -> None:
    _, document_id = await self._seed(session)
    assert await scalar(session, "SELECT admission_state FROM document_attachments WHERE id = :id", id=document_id) == "admitted"

  async def test_allows_one_current_classification_per_document(self, session: AsyncSession) -> None:
    s, document_id = await self._seed(session)
    async with refused(session, "idx_document_classifications_current"):
      await insert_classification(session, s, document_id, "other", 0.5, "ask")

  async def test_lets_a_member_read_and_a_stranger_see_nothing(self, session: AsyncSession) -> None:
    s, document_id = await self._seed(session)
    stranger = await insert_user(session)
    query = select(DocumentClassification.doc_type).where(DocumentClassification.document_id == document_id)
    async with company_scope(session, s.user_id, s.company_id):
      assert (await session.execute(query)).scalars().all() == ["receipt"]
    async with company_scope(session, stranger, s.company_id):
      assert (await session.execute(query)).scalars().all() == []

  async def test_rejects_an_admission_state_outside_held_or_admitted(self, session: AsyncSession) -> None:
    _, document_id = await self._seed(session)
    async with refused(session, "admission_state"):
      await session.execute(text("UPDATE document_attachments SET admission_state = 'lost' WHERE id = :id"), {"id": document_id})


class TestDocumentPagesAndSearch:
  async def _seed(self, session: AsyncSession, s: Seeded | None = None) -> tuple[Seeded, UUID]:
    s = s or await seed_company(session)
    document_id = await insert_document(session, s, "hyresavtal.pdf")
    await insert_page(session, s, document_id, 1, "Hyresavtal för lokalen på Vasagatan 12.")
    await insert_page(session, s, document_id, 2, "Hyran uppgår till 19 300 kronor per månad exklusive moms.")
    return s, document_id

  async def test_lets_a_member_read_the_pages_and_a_stranger_see_none(self, session: AsyncSession) -> None:
    s, document_id = await self._seed(session)
    stranger = await insert_user(session)
    query = select(DocumentPage.page_no).where(DocumentPage.document_id == document_id).order_by(DocumentPage.page_no)
    async with company_scope(session, s.user_id, s.company_id):
      assert (await session.execute(query)).scalars().all() == [1, 2]
    async with company_scope(session, stranger, s.company_id):
      assert (await session.execute(query)).scalars().all() == []

  async def test_finds_the_page_by_a_swedish_stemmed_query_with_a_highlighted_snippet(self, session: AsyncSession) -> None:
    s, document_id = await self._seed(session)
    hits = await search_document_pages(session, s.company_id, "hyran månad", 10)
    assert len(hits) == 1
    assert (hits[0]["document_id"], hits[0]["page_no"], hits[0]["file_name"]) == (document_id, 2, "hyresavtal.pdf")
    assert "<b>" in hits[0]["headline"]

  async def test_answers_nothing_for_another_company(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    """The signed-in user of the `client` fixture searches; the pages belong to a company they are not a member of."""
    await self._seed(session)
    res = await client.get("/documents/search?q=hyran")
    assert res.status_code == 200
    assert res.json()["data"] == []


class TestDocumentLinks:
  """document_links' select policy ("view own-company document links"). Its tenancy case lived on GET
  /documents/{id}/links until that route went upstream (f55bc8614); the arkiv readers that remain are not ported."""

  async def test_lets_a_member_read_the_links_and_a_stranger_see_none(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    document_id = await insert_document(session, s, "faktura.pdf")
    asset_id = (
      await session.execute(
        text("""
          INSERT INTO assets
            (company_id, user_id, name, category, acquisition_date, acquisition_cost, useful_life_months,
             bas_asset_account, bas_accumulated_account, bas_expense_account)
          VALUES (:c, :u, 'Bil', 'vehicle', '2026-01-01', 100000, 60, '1240', '1249', '7832')
          RETURNING id
        """),
        {"c": s.company_id, "u": s.user_id},
      )
    ).scalar_one()
    await session.execute(
      text("""
        INSERT INTO document_links (company_id, document_id, target_kind, asset_id, basis, method)
        VALUES (:c, :d, 'asset', :a, 'proven', 'person')
      """),
      {"c": s.company_id, "d": document_id, "a": asset_id},
    )
    stranger = await insert_user(session)
    query = select(DocumentLink.asset_id).where(DocumentLink.document_id == document_id)
    async with company_scope(session, s.user_id, s.company_id):
      assert (await session.execute(query)).scalars().all() == [asset_id]
    async with company_scope(session, stranger, s.company_id):
      assert (await session.execute(query)).scalars().all() == []
