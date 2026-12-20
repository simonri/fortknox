"""src/lib/documents/__tests__/reading-correction.test.ts: mirror_corrected_reading_to_document writes a person's
correction onto the document row, keeps the model's reading once, and never raises.

The TS queued mock answers; here the rows are real, the locked period is a real lock the trigger refuses, and the
other failures are a repository.fetch that answers (or raises) an error.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.documents import reading_correction, repository
from api.documents.reading_correction import mirror_corrected_reading_to_document
from api.documents.repository import Fetched
from api.tests.documents.conftest import insert_doc
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MODEL = {"supplier": {"name": "Telia"}, "totals": {"total": 500}}
PERSON = {"supplier": {"name": "Telia Sverige AB"}, "totals": {"total": 500}}
T1 = "2026-10-01T08:00:00+00:00"


async def document_row(session: AsyncSession, document_id: UUID) -> dict[str, Any]:
  result = await session.execute(
    text("""
      SELECT extracted_data, to_json(extracted_at) #>> '{}' AS extracted_at, extraction_model, model_reading
      FROM document_attachments WHERE id = :id
    """),
    {"id": document_id},
  )
  return dict(result.mappings().one())


async def mirror(session: AsyncSession, seeded: Seeded, document_id: UUID | None) -> str:
  return await mirror_corrected_reading_to_document(
    session, document_id=str(document_id) if document_id else None, company_id=seeded.company_id, reading=PERSON
  )


class TestMirrorCorrectedReadingToDocument:
  async def test_writes_the_correction_and_keeps_the_models_reading_the_first_time(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded, extracted_data=MODEL, extracted_at=T1, extraction_model="claude-sonnet")

    assert await mirror(session, seeded, doc) == "mirrored"

    row = await document_row(session, doc)
    assert row["extracted_data"] == PERSON
    assert row["model_reading"] == {"extracted_data": MODEL, "extraction_model": "claude-sonnet", "extracted_at": T1}

  async def test_leaves_the_kept_copy_alone_on_a_second_correction_and_the_model_stamps_as_they_were(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded, extracted_data=MODEL, extracted_at=T1, extraction_model="claude-sonnet")
    assert await mirror(session, seeded, doc) == "mirrored"
    await session.execute(
      text("UPDATE document_attachments SET extracted_data = CAST(:d AS jsonb) WHERE id = :id"),
      {"d": '{"supplier": {"name": "first edit"}}', "id": doc},
    )

    assert await mirror(session, seeded, doc) == "mirrored"

    row = await document_row(session, doc)
    assert row["extracted_data"] == PERSON
    assert row["model_reading"] == {"extracted_data": MODEL, "extraction_model": "claude-sonnet", "extracted_at": T1}
    assert row["extracted_at"] == T1
    assert row["extraction_model"] == "claude-sonnet"

  async def test_keeps_no_model_reading_when_none_was_ever_made(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded, extracted_at=T1, extraction_model="skipped:no_ai_entitlement")

    assert await mirror(session, seeded, doc) == "mirrored"

    row = await document_row(session, doc)
    assert row["extracted_data"] == PERSON
    assert row["model_reading"] is None

  async def test_skips_a_document_whose_verifikat_sits_in_a_locked_period_without_raising(self, session: AsyncSession) -> None:
    locked = await seed_company(session)
    entry = await insert_posted_journal_entry(session, locked, voucher_number=1)
    doc = await insert_doc(session, locked, extracted_data=MODEL, extracted_at=T1, extraction_model="claude-sonnet", journal_entry_id=entry)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": locked.fiscal_period_id})

    assert await mirror(session, locked, doc) == "locked"

    row = await document_row(session, doc)
    assert row["extracted_data"] == MODEL
    assert row["model_reading"] is None

  async def test_reports_any_other_failure_as_failed_never_raising(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    doc = await insert_doc(session, seeded, extracted_data=MODEL, extracted_at=T1, extraction_model="claude-sonnet")
    real_fetch = repository.fetch
    statements: list[str] = []

    async def failing_update(session: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> Fetched:
      statements.append(sql)
      if "UPDATE" in sql:
        return Fetched(rows=[], error={"message": "connection reset"})
      return await real_fetch(session, sql, params)

    monkeypatch.setattr(reading_correction.repository, "fetch", failing_update)
    assert await mirror(session, seeded, doc) == "failed"

    async def failing_read(session: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> Fetched:
      statements.append(sql)
      return Fetched(rows=[], error={"message": "timeout"})

    statements.clear()
    monkeypatch.setattr(reading_correction.repository, "fetch", failing_read)
    assert await mirror(session, seeded, doc) == "failed"
    assert not any("UPDATE" in s for s in statements)

    async def raising(session: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> Fetched:
      raise RuntimeError("socket closed")

    monkeypatch.setattr(reading_correction.repository, "fetch", raising)
    assert await mirror(session, seeded, doc) == "failed"

    monkeypatch.undo()
    assert (await document_row(session, doc))["extracted_data"] == MODEL

  async def test_does_nothing_for_an_item_without_a_document_or_a_document_outside_the_company(self, session: AsyncSession, seeded: Seeded) -> None:
    assert await mirror(session, seeded, None) == "no_document"
    assert await mirror(session, seeded, uuid4()) == "no_document"

    other = await seed_company(session)
    theirs = await insert_doc(session, other, extracted_data=MODEL, extracted_at=T1, extraction_model="claude-sonnet")
    assert await mirror(session, seeded, theirs) == "no_document"
    assert (await document_row(session, theirs))["extracted_data"] == MODEL
