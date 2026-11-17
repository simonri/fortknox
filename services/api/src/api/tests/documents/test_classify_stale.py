"""Port of src/lib/documents/classify/__tests__/stale.test.ts (3 cases).

The TS queued Supabase answers per query; here the verdicts, jobs and documents are rows, and enqueueDocumentJob is
replaced by a recorder as the TS mocked it.
"""

from typing import Any
from uuid import UUID

import pytest
from api.documents import service as documents_service
from api.documents.classify.rules import CLASSIFY_RULES, is_stale_verdict
from api.documents.classify.stale import requeue_stale_verdicts
from api.tests.documents.conftest import insert_classification, insert_doc
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def verdict(doc: str, **over: Any) -> dict[str, Any]:
  return {"document_id": doc, "company_id": "company-1", "doc_type": "customer_invoice", "rules_version": None, "created_at": "2026-09-21T20:00:00Z", **over}


@pytest.fixture
def enqueued(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
  calls: list[tuple[str, str, str]] = []

  async def enqueue(_session: AsyncSession, company_id: str, document_id: str, kind: str) -> bool:
    calls.append((company_id, document_id, kind))
    return True

  monkeypatch.setattr(documents_service, "enqueue_document_job", enqueue)
  return calls


class TestIsStaleVerdict:
  async def test_is_stale_when_made_under_another_version_or_unversioned_from_before_the_rule_for_its_type_changed(self) -> None:
    assert is_stale_verdict(verdict("a")) is True
    assert is_stale_verdict(verdict("b", rules_version="2026-09-20")) is True
    assert is_stale_verdict(verdict("c", rules_version=CLASSIFY_RULES.version)) is False
    assert is_stale_verdict(verdict("d", created_at="2026-09-27T12:00:00Z")) is False
    assert is_stale_verdict(verdict("e", doc_type="agreement.loan", created_at="2026-09-01T00:00:00Z")) is False
    assert is_stale_verdict(verdict("f", doc_type="decision.skatteverket", created_at="2026-09-25T10:00:00Z")) is True
    assert is_stale_verdict(verdict("g", doc_type="decision.skatteverket", created_at="2026-09-25T20:00:00Z")) is False


class TestRequeueStaleVerdicts:
  async def _doc(self, session: AsyncSession, seeded: Seeded, name: str, *, pages_read_at: str | None, admission_state: str, created_at: str) -> UUID:
    doc = await insert_doc(session, seeded, file_name=f"{name}.pdf", pages_read_at=pages_read_at, admission_state=admission_state)
    await insert_classification(session, seeded, doc, doc_type="customer_invoice", created_at=created_at)
    return doc

  async def test_queues_the_oldest_stale_verdicts_up_to_the_limit_leaving_out_busy_or_failed_jobs_and_documents_with_no_pages(
    self, session: AsyncSession, seeded: Seeded, enqueued: list[tuple[str, str, str]]
  ) -> None:
    read = "2026-09-21T00:00:00Z"
    old = await self._doc(session, seeded, "old", pages_read_at=read, admission_state="admitted", created_at="2026-09-21T20:00:00Z")
    failed = await self._doc(session, seeded, "failed", pages_read_at=read, admission_state="admitted", created_at="2026-09-21T20:00:01Z")
    await self._doc(session, seeded, "unread", pages_read_at=None, admission_state="admitted", created_at="2026-09-21T20:00:02Z")
    await self._doc(session, seeded, "fresh", pages_read_at=read, admission_state="admitted", created_at="2026-09-27T12:00:00Z")
    also_old = await self._doc(session, seeded, "also-old", pages_read_at=read, admission_state="held", created_at="2026-09-21T20:00:03Z")
    await self._doc(session, seeded, "over-limit", pages_read_at=read, admission_state="admitted", created_at="2026-09-21T20:00:04Z")
    for doc, status in ((failed, "failed"), (old, "done")):
      await session.execute(
        text("INSERT INTO document_jobs (company_id, document_id, kind, status) VALUES (:c, :d, 'classify', :s)"),
        {"c": seeded.company_id, "d": doc, "s": status},
      )
    out = await requeue_stale_verdicts(session, 2)
    # The TS double answered all six rows whatever .limit() said (five stale); the query asks for limit * 2 = 4, the
    # oldest first, so the database answers the four oldest and "over-limit" (the fifth) is never a candidate.
    assert out.to_dict() == {"candidates": 4, "queued": 2, "skipped": 2}
    assert [c[1] for c in enqueued] == [str(old), str(also_old)]
    assert all(c[2] == "classify" for c in enqueued)

  async def test_does_nothing_when_no_verdict_is_stale(self, session: AsyncSession, seeded: Seeded, enqueued: list[tuple[str, str, str]]) -> None:
    doc = await insert_doc(session, seeded, pages_read_at="2026-09-21T00:00:00Z")
    await insert_classification(session, seeded, doc, doc_type="customer_invoice", rules_version=CLASSIFY_RULES.version, created_at="2026-09-21T20:00:00Z")
    out = await requeue_stale_verdicts(session, 10)
    assert out.to_dict() == {"candidates": 0, "queued": 0, "skipped": 0}
    assert enqueued == []


class TestEnqueueDocumentJob:
  """The `enqueue_document_job` RPC the TS mocked here (ported early with queue.ts's enqueueDocumentJob)."""

  async def test_queues_once_and_requeues_a_finished_job(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded)
    assert await documents_service.enqueue_document_job(session, seeded.company_id, doc, "classify") is True
    assert await documents_service.enqueue_document_job(session, seeded.company_id, doc, "classify") is False
    await session.execute(text("UPDATE document_jobs SET status = 'failed', attempts = 5, last_error = 'x' WHERE document_id = :d"), {"d": doc})
    assert await documents_service.enqueue_document_job(session, seeded.company_id, doc, "classify") is True
    job = (await session.execute(text("SELECT status, attempts, last_error FROM document_jobs WHERE document_id = :d"), {"d": doc})).one()
    assert tuple(job) == ("queued", 0, None)
