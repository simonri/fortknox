"""Port of tests/pg/document-jobs.pg.test.ts (arkiv phase 3), against the Python ports of the queue RPCs
(api.documents.service.enqueue_document_job, api.documents.repository.claim_document_jobs,
enqueue_missing_document_extractions and save_document_extraction).

The job queue: one job per step per document, claimed with SKIP LOCKED, queued again only once finished. The record:
saved through save_document_extraction (supersedes in one transaction, refuses a stale base), one current row per
document, readable by members only, gone with its document.

Accounted's RLS read policies are the company scope here (PLAN 4.1 step 4, 4.2). Not ported, as RLS/grant plumbing
with no counterpart: "keeps the queue from members" and the member EXECUTE denials of claim_document_jobs,
enqueue_document_job and save_document_extraction (the bad batch size half of that case is ported), and the member
UPDATE of document_extractions touching nothing (no member write path exists; api.documents.extract writes it).
"shows software agents to every signed-in user and a person's agent to that person only" is the agents read policy,
agent's policy row (agents.view software agents and your own), and is left to agent's port.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.documents.repository import RpcError, claim_document_jobs, enqueue_missing_document_extractions, save_document_extraction
from api.documents.service import enqueue_document_job
from api.models.documents import DocumentExtraction
from api.models.platform import Activity
from api.tests.fixtures.pg import Seeded, insert_user, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_document(session: AsyncSession, s: Seeded, doc_type: str | None = None) -> UUID:
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments
        (id, user_id, company_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source, doc_type, page_count)
      VALUES (:id, :u, :c, 'avtal.pdf', 'application/pdf', 1024, :path, :sha, 'file_upload', :doc_type, :pages)
    """),
    {
      "id": document_id,
      "u": s.user_id,
      "c": s.company_id,
      "path": f"documents/{s.company_id}/{document_id}.pdf",
      "sha": uuid4().hex.ljust(64, "0"),
      "doc_type": doc_type,
      "pages": 3 if doc_type else None,
    },
  )
  return document_id


async def claim(session: AsyncSession, batch_size: int, worker: str, as_of: datetime | None = None) -> list[dict[str, Any]]:
  """As of now, or as of `as_of`: then only jobs due by that time are claimed."""
  return await claim_document_jobs(session, batch_size, worker, as_of)


@pytest_asyncio.fixture
async def s(session: AsyncSession) -> Seeded:
  # The claim spans every tenant by design: drop any claimable far-past leftovers before the ordering assertions.
  await session.execute(text("DELETE FROM document_jobs WHERE run_after < '2001-01-01'"))
  return await seed_company(session)


class TestDocumentJobs:
  async def test_queues_one_job_per_step_per_document_and_again_only_once_it_finished(self, session: AsyncSession, s: Seeded) -> None:
    doc = await insert_document(session, s)
    assert await enqueue_document_job(session, s.company_id, doc, "read") is True
    assert await enqueue_document_job(session, s.company_id, doc, "read") is False
    await session.execute(text("UPDATE document_jobs SET status = 'done', attempts = 1, result = 'read 1 pages (pdf_text)' WHERE document_id = :d"), {"d": doc})
    assert await enqueue_document_job(session, s.company_id, doc, "read") is True
    rows = (await session.execute(text("SELECT status, attempts, result FROM document_jobs WHERE document_id = :d"), {"d": doc})).all()
    assert [tuple(r) for r in rows] == [("queued", 0, None)]

  async def test_claims_the_longest_due_job_first_marks_it_running_and_counts_the_attempt(self, session: AsyncSession, s: Seeded) -> None:
    older, newer, later = (await insert_document(session, s), await insert_document(session, s), await insert_document(session, s))
    await session.execute(
      text("""
        INSERT INTO document_jobs (company_id, document_id, kind, run_after) VALUES
          (:c, :a, 'read', '2000-01-01'), (:c, :b, 'read', '2000-01-02'), (:c, :l, 'read', now() + interval '1 hour')
      """),
      {"c": s.company_id, "a": older, "b": newer, "l": later},
    )
    # As of 2000-01-03, so no other company's due job is drawn instead (the claim draws a company per job;
    # document-jobs-fair-claim): within one company the longest-due job goes first.
    as_of = datetime(2000, 1, 3, tzinfo=UTC)
    first = await claim(session, 1, "worker-1", as_of)
    assert [(r["document_id"], r["attempts"]) for r in first] == [(str(older), 1)]
    second = await claim(session, 1, "worker-2", as_of)
    assert [r["document_id"] for r in second] == [str(newer)]
    row = (await session.execute(text("SELECT status, locked_by FROM document_jobs WHERE document_id = :d"), {"d": older})).one()
    assert tuple(row) == ("running", "worker-1")
    # Settled, as the worker would settle them: locked as of 2000-01-03, a claim as of now would take them over as abandoned.
    await session.execute(
      text("UPDATE document_jobs SET status = 'done', locked_at = NULL, locked_by = NULL WHERE document_id = ANY(:ids)"), {"ids": [older, newer]}
    )
    assert [r for r in await claim(session, 500, "worker-3") if r["document_id"] == str(later)] == []

  async def test_fills_a_batch_one_job_per_company_a_round_and_only_with_jobs_due_by_the_claims_time(self, session: AsyncSession, s: Seeded) -> None:
    """Python-only, the shape of 20261123093100 (the fairness itself is document-jobs-fair-claim's, documents.tests.02):
    a company that queued three jobs first does not take a batch of two from a company with one job due later."""
    other = await seed_company(session)
    bulk = [await insert_document(session, s) for _ in range(3)]
    lone = await insert_document(session, other)
    not_due = await insert_document(session, other)
    await session.execute(
      text("""
        INSERT INTO document_jobs (company_id, document_id, kind, run_after) VALUES
          (:c, :a, 'read', '2000-01-01'), (:c, :b, 'read', '2000-01-01 00:01'), (:c, :d, 'read', '2000-01-01 00:02'),
          (:o, :l, 'read', '2000-01-02'), (:o, :n, 'read', '2000-01-05')
      """),
      {"c": s.company_id, "a": bulk[0], "b": bulk[1], "d": bulk[2], "o": other.company_id, "l": lone, "n": not_due},
    )
    claimed = await claim(session, 2, "worker-1", datetime(2000, 1, 3, tzinfo=UTC))
    assert sorted(r["document_id"] for r in claimed) == sorted([str(bulk[0]), str(lone)])
    # Rounds until the batch is full: the company with jobs left gives one a round, and the job due later stays.
    rest = await claim(session, 5, "worker-2", datetime(2000, 1, 3, tzinfo=UTC))
    assert [r["document_id"] for r in rest] == [str(bulk[1]), str(bulk[2])]

  async def test_takes_over_a_job_whose_worker_died_and_gives_up_after_max_attempts(self, session: AsyncSession, s: Seeded) -> None:
    doc = await insert_document(session, s)
    await session.execute(
      text("""
        INSERT INTO document_jobs (company_id, document_id, kind, status, attempts, locked_at, run_after)
        VALUES (:c, :d, 'extract', 'running', 1, now() - interval '11 minutes', '2000-01-01')
      """),
      {"c": s.company_id, "d": doc},
    )
    taken = [r for r in await claim(session, 500, "worker-4") if r["document_id"] == str(doc)]
    assert [r["attempts"] for r in taken] == [2]
    await session.execute(text("UPDATE document_jobs SET status = 'failed', attempts = max_attempts WHERE document_id = :d"), {"d": doc})
    assert [r for r in await claim(session, 500, "worker-5") if r["document_id"] == str(doc)] == []

  async def test_rejects_a_bad_batch_size(self, session: AsyncSession, s: Seeded) -> None:
    with pytest.raises(RpcError, match="p_batch_size"):
      await claim(session, 0, "worker")

  async def test_backfills_extraction_only_for_admitted_typed_read_documents_of_the_given_companies(self, session: AsyncSession, s: Seeded) -> None:
    other = await seed_company(session)
    typed = await insert_document(session, other, "agreement.loan")
    await insert_document(session, other)
    held = await insert_document(session, other, "receipt")
    await session.execute(text("UPDATE document_attachments SET admission_state = 'held' WHERE id = :d"), {"d": held})

    assert await enqueue_missing_document_extractions(session, [str(other.company_id)], 50) == 1
    assert await enqueue_missing_document_extractions(session, [str(other.company_id)], 50) == 0
    queued = (
      (await session.execute(text("SELECT document_id FROM document_jobs WHERE company_id = :c AND kind = 'extract'"), {"c": other.company_id})).scalars().all()
    )
    assert queued == [typed]
    await session.execute(text("UPDATE document_jobs SET status = 'failed', attempts = max_attempts WHERE document_id = :d"), {"d": typed})
    assert await enqueue_missing_document_extractions(session, [str(other.company_id)], 50) == 0
    assert await enqueue_missing_document_extractions(session, [str(uuid4())], 50) == 0


class TestDocumentExtractions:
  @pytest_asyncio.fixture
  async def record(self, session: AsyncSession, s: Seeded) -> dict[str, Any]:
    document_id = await insert_document(session, s, "agreement.loan")
    await session.execute(
      text("INSERT INTO extraction_schemas (schema_type, version, json_schema, field_kinds) VALUES ('agreement.loan', 1, '{}', '{}') ON CONFLICT DO NOTHING")
    )
    agent_id = await scalar(session, "INSERT INTO agents (kind, name, version) VALUES ('software', 'arkiv.extract', :v) RETURNING id", v=f"test-{uuid4()}")
    activity_id = await scalar(
      session,
      """
      INSERT INTO activities (company_id, document_id, agent_id, kind, started_at, ended_at, outcome)
      VALUES (:c, :d, :a, 'extract', now(), now(), 'review') RETURNING id
      """,
      c=s.company_id,
      d=document_id,
      a=agent_id,
    )
    return {"document_id": document_id, "activity_id": activity_id, "seeded": s}

  async def save(self, session: AsyncSession, record: dict[str, Any], supersedes_id: str | None, extraction_pass: str = "consensus", version: int = 1) -> str:
    return await save_document_extraction(
      session,
      document_id=str(record["document_id"]),
      supersedes_id=supersedes_id,
      activity_id=str(record["activity_id"]),
      schema_type="agreement.loan",
      schema_version=version,
      extraction_pass=extraction_pass,
      payload='{"principal": {"value": 1000000}}',
      validation="[]",
      review_fields=["interest_rate"],
    )

  async def current_id(self, session: AsyncSession, record: dict[str, Any]) -> str:
    return str(await scalar(session, "SELECT id FROM document_extractions WHERE document_id = :d AND is_current", d=record["document_id"]))

  async def test_saves_the_first_record_supersedes_it_with_the_next_and_stamps_the_document(self, session: AsyncSession, record: dict[str, Any]) -> None:
    first = await self.save(session, record, None)
    second = await self.save(session, record, first, "human")
    rows = {
      (str(r.id), r.is_current, str(r.supersedes_id) if r.supersedes_id else None)
      for r in (
        await session.execute(text("SELECT id, is_current, supersedes_id FROM document_extractions WHERE document_id = :d"), {"d": record["document_id"]})
      ).all()
    }
    assert rows >= {(first, False, None), (second, True, first)}
    assert await scalar(session, "SELECT fields_extracted_at FROM document_attachments WHERE id = :d", d=record["document_id"]) is not None

  async def test_refuses_a_stale_base_an_unregistered_schema_version_and_an_unknown_pass_changing_nothing(
    self, session: AsyncSession, record: dict[str, Any]
  ) -> None:
    await self.save(session, record, None)
    before = await self.current_id(session, record)
    with pytest.raises(RpcError, match="changed since it was read"):
      await self.save(session, record, None)
    with pytest.raises(Exception, match="document_extractions_schema_type_schema_version_fkey"):
      await self.save(session, record, before, "consensus", 99)
    with pytest.raises(Exception, match="document_extractions_pass_check"):
      await self.save(session, record, before, "guess")
    assert await self.current_id(session, record) == before

  async def test_allows_one_current_record_per_document(self, session: AsyncSession, record: dict[str, Any]) -> None:
    await self.save(session, record, None)
    async with refused(session, "idx_document_extractions_current"):
      await session.execute(
        text("""
          INSERT INTO document_extractions (company_id, document_id, activity_id, schema_type, schema_version, pass, payload)
          VALUES (:c, :d, :a, 'agreement.loan', 1, 'human', '{}')
        """),
        {"c": record["seeded"].company_id, "d": record["document_id"], "a": record["activity_id"]},
      )

  async def test_lets_members_read_the_record_and_its_activity_and_shows_strangers_nothing(self, session: AsyncSession, record: dict[str, Any]) -> None:
    await self.save(session, record, None)
    s: Seeded = record["seeded"]
    stranger = await insert_user(session)

    async def read(user_id: UUID) -> dict[str, list[Any]]:
      async with company_scope(session, user_id, s.company_id):
        extractions = (
          (
            await session.execute(
              select(DocumentExtraction.review_fields).where(DocumentExtraction.document_id == record["document_id"], DocumentExtraction.is_current.is_(True))
            )
          )
          .scalars()
          .all()
        )
        activities = (await session.execute(select(Activity.kind).where(Activity.id == record["activity_id"]))).scalars().all()
      return {"extractions": list(extractions), "activities": list(activities)}

    assert await read(s.user_id) == {"extractions": [["interest_rate"]], "activities": ["extract"]}
    assert await read(stranger) == {"extractions": [], "activities": []}

  async def test_removes_the_record_its_activities_and_its_jobs_with_the_document(self, session: AsyncSession, record: dict[str, Any]) -> None:
    await self.save(session, record, None)
    document_id = record["document_id"]
    await session.execute(
      text("INSERT INTO document_jobs (company_id, document_id, kind) VALUES (:c, :d, 'extract')"), {"c": record["seeded"].company_id, "d": document_id}
    )
    await session.execute(text("DELETE FROM document_attachments WHERE id = :d"), {"d": document_id})
    counts = (
      await session.execute(
        text("""
          SELECT (SELECT count(*) FROM document_extractions WHERE document_id = :d)::int AS extractions,
                 (SELECT count(*) FROM activities WHERE document_id = :d)::int AS activities,
                 (SELECT count(*) FROM document_jobs WHERE document_id = :d)::int AS jobs
        """),
        {"d": document_id},
      )
    ).one()
    assert tuple(counts) == (0, 0, 0)
