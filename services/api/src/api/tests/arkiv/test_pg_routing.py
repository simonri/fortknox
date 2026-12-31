"""Port of tests/pg/arkiv-routing.pg.test.ts (arkiv phases 7 and 8), against the Python port of claim_document_job_for
(api.documents.repository).

One document's next step can be claimed on its own for the person watching an upload, an inbox item remembers that Arkiv
routed it elsewhere, and a question is an activity of its own kind. Not ported, as grant plumbing with no counterpart: the
member EXECUTE denial of claim_document_job_for.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.documents.repository import claim_document_job_for
from api.models.purchasing import InvoiceInboxItem
from api.tests.arkiv.conftest import insert
from api.tests.documents.conftest import insert_doc, rows
from api.tests.fixtures.pg import Seeded, insert_user, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_document(session: AsyncSession, s: Seeded) -> UUID:
  return await insert_doc(session, s, file_name="kvitto.jpg", mime_type="image/jpeg")


class TestClaimDocumentJobFor:
  async def test_claims_the_one_due_job_of_that_document_a_failed_one_at_once_and_nothing_of_another_document(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    doc, other = await insert_document(session, s), await insert_document(session, s)
    await session.execute(
      text("""
        INSERT INTO document_jobs (company_id, document_id, kind, status, attempts, run_after) VALUES
          (:c, :d, 'read', 'failed', 1, now() + interval '30 minutes'),
          (:c, :o, 'read', 'queued', 0, now() - interval '1 minute')
      """),
      {"c": s.company_id, "d": doc, "o": other},
    )

    async def claim() -> list[tuple[Any, ...]]:
      return [(j["document_id"], j["kind"], j["attempts"]) for j in await claim_document_job_for(session, str(doc), "pipeline:test")]

    assert await claim() == [(str(doc), "read", 2)]
    assert await claim() == []
    jobs = "SELECT status, locked_by FROM document_jobs WHERE document_id = :d"
    assert await rows(session, jobs, d=doc) == [{"status": "running", "locked_by": "pipeline:test"}]
    assert await rows(session, jobs, d=other) == [{"status": "queued", "locked_by": None}]


class TestInvoiceInboxItemsRoutingColumns:
  async def test_records_where_arkiv_sent_an_item_and_lets_members_read_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    item = await insert(
      session,
      "invoice_inbox_items",
      company_id=s.company_id,
      user_id=s.user_id,
      status="received",
      source="upload",
      document_id=await insert_document(session, s),
      routed_to_arkiv_at="2026-09-15T10:00:00Z",
      routed_doc_type="agreement.loan",
    )

    async def read(user_id: UUID) -> list[tuple[str | None, bool]]:
      async with company_scope(session, user_id, s.company_id):
        found = await session.execute(select(InvoiceInboxItem.routed_doc_type, InvoiceInboxItem.routed_to_arkiv_at).where(InvoiceInboxItem.id == item))
        return [(doc_type, at is not None) for doc_type, at in found]

    assert await read(s.user_id) == [("agreement.loan", True)]
    assert await read(await insert_user(session)) == []


class TestActivitiesAfterPhase8:
  async def test_records_a_question_asked_of_a_document_as_its_own_kind_of_activity(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    at = "2026-09-15T10:00:00Z"
    asked = {
      "company_id": s.company_id,
      "document_id": await insert_document(session, s),
      "agent_id": await insert(session, "agents", kind="software", name="mcp.ask", version=f"test-{uuid4()}"),
      "started_at": at,
      "ended_at": at,
      "outcome": "settled",
    }
    activity = await insert(session, "activities", **asked, kind="ask", detail={"question": "Vad är uppsägningstiden?", "answered": True})
    assert await scalar(session, "SELECT kind FROM activities WHERE id = :id", id=activity) == "ask"
    async with refused(session, "activities_kind_check"):
      await insert(session, "activities", **asked, kind="guess")
