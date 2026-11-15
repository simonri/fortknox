"""Port of src/lib/processing-history/__tests__/append.test.ts, against the migrated database instead of a mocked
service client: a real processing_history row, and a real foreign-key refusal for an unregistered event type."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.audit.processing_history import (
  PROCESSING_EVENT_TYPES,
  AppendEventInput,
  append_processing_history,
  append_processing_history_batch,
  append_processing_history_with_session,
  prepare_processing_history_row,
)
from api.common.zod import ZodValidationError
from api.tests.fixtures.pg import insert_company, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

CORRELATION = UUID("22222222-2222-4222-8222-222222222222")


@pytest_asyncio.fixture
async def company_id(session: AsyncSession) -> UUID:
  return await insert_company(session, await insert_user(session))


def base_input(company_id: UUID, **overrides: Any) -> AppendEventInput:
  fields: dict[str, Any] = {
    "company_id": company_id,
    "correlation_id": CORRELATION,
    "aggregate_type": "System",
    "aggregate_id": CORRELATION,
    "event_type": "OAuthClientRevoked",
    "payload": {"client_id": "33333333-3333-4333-8333-333333333333"},
    "actor": {"type": "user", "id": "44444444-4444-4444-8444-444444444444"},
    "occurred_at": datetime(2026, 9, 1, 10, 0, tzinfo=UTC),
  }
  return AppendEventInput(**(fields | overrides))


async def stored(session: AsyncSession, event_id: UUID) -> dict[str, Any] | None:
  row = (await session.execute(text("SELECT * FROM processing_history WHERE event_id = :id"), {"id": event_id})).mappings().one_or_none()
  return dict(row) if row else None


class TestProcessingEventTypes:
  def test_is_sorted_and_free_of_duplicates(self) -> None:
    assert list(PROCESSING_EVENT_TYPES) == sorted(PROCESSING_EVENT_TYPES)
    assert len(set(PROCESSING_EVENT_TYPES)) == len(PROCESSING_EVENT_TYPES)

  @pytest.mark.asyncio
  async def test_rejects_an_event_type_no_migration_registers(self, session: AsyncSession) -> None:
    # The TS's guard was the compiler (an unregistered literal is a type error). Here the guard is the table: every
    # type in the catalog is registered in processing_event_types, so none can fail the FK and vanish.
    registered = set((await session.execute(text("SELECT event_type FROM processing_event_types"))).scalars())
    assert set(PROCESSING_EVENT_TYPES) - registered == set()
    assert "SomethingNobodyRegistered" not in registered


class TestAppendProcessingHistoryWithSession:
  @pytest.mark.asyncio
  async def test_writes_the_event_row_and_returns_the_generated_event_id(self, session: AsyncSession, company_id: UUID) -> None:
    event_id = await append_processing_history_with_session(session, base_input(company_id))
    row = await stored(session, event_id)
    assert row is not None
    assert row["company_id"] == company_id
    assert row["correlation_id"] == CORRELATION
    assert row["causation_id"] is None
    assert row["aggregate_type"] == "System"
    assert row["aggregate_id"] == CORRELATION
    assert row["event_type"] == "OAuthClientRevoked"
    assert row["payload"] == {"client_id": "33333333-3333-4333-8333-333333333333"}
    assert row["payload_schema_version"] == 1
    assert row["occurred_at"] == datetime(2026, 9, 1, 10, 0, tzinfo=UTC)
    assert prepare_processing_history_row(base_input(company_id))["occurred_at"] == "2026-09-01T10:00:00.000Z"

  @pytest.mark.asyncio
  async def test_throws_with_the_event_type_when_the_insert_fails(self, session: AsyncSession, company_id: UUID) -> None:
    # The FK violation on an unregistered event type arrives here; every call site swallows it, so the message is the
    # only trace and must name the type. The caller's transaction survives (the insert ran in a savepoint).
    with pytest.raises(RuntimeError, match="SomethingNobodyRegistered") as info:
      await append_processing_history_with_session(session, base_input(company_id, event_type="SomethingNobodyRegistered"))
    assert "violates foreign key constraint" in str(info.value)
    assert (await session.execute(text("SELECT 1"))).scalar_one() == 1

  @pytest.mark.asyncio
  async def test_rejects_a_payload_carrying_a_personnummer(self, session: AsyncSession, company_id: UUID) -> None:
    before = (await session.execute(text("SELECT count(*) FROM processing_history"))).scalar_one()
    with pytest.raises(ZodValidationError):
      await append_processing_history_with_session(session, base_input(company_id, payload={"note": "900101-1234"}))
    assert (await session.execute(text("SELECT count(*) FROM processing_history"))).scalar_one() == before

  @pytest.mark.parametrize(
    ("payload", "received"),
    [("x", "string"), (1, "number"), (1.5, "number"), (float("nan"), "NaN"), (True, "boolean"), (None, "null"), ([], "array"), ([1], "array")],
  )
  def test_names_a_non_record_payload_as_zod_does(self, payload: Any, received: str) -> None:
    # Unreachable for typed callers; Zod's wording recorded from piiSafePayload.parse in Node.
    with pytest.raises(ZodValidationError) as caught:
      prepare_processing_history_row(base_input(CORRELATION, payload=payload))
    assert [issue.message for issue in caught.value.issues] == [f"Invalid input: expected record, received {received}"]

  @pytest.mark.asyncio
  async def test_accepts_a_payload_of_uuids_counts_and_booleans(self, session: AsyncSession, company_id: UUID) -> None:
    event_id = await append_processing_history_with_session(
      session, base_input(company_id, event_type="AttachmentsTruncated", payload={"total": 24, "processed": 20, "dropped": 4})
    )
    row = await stored(session, event_id)
    assert row is not None
    assert row["event_type"] == "AttachmentsTruncated"
    assert row["payload"] == {"total": 24, "processed": 20, "dropped": 4}


class TestOwnTransactionVariants:
  @pytest.mark.asyncio
  async def test_append_and_batch_write_through_the_sessionmaker(self, session: AsyncSession, company_id: UUID) -> None:
    sessionmaker = async_sessionmaker(bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")
    single = await append_processing_history(sessionmaker, base_input(company_id))
    batch = await append_processing_history_batch(sessionmaker, [base_input(company_id), base_input(company_id, event_type="DocumentIngested")])
    assert len(batch) == 2
    for event_id in (single, *batch):
      assert await stored(session, event_id) is not None
    assert await append_processing_history_batch(sessionmaker, []) == []

  @pytest.mark.asyncio
  async def test_batch_validates_every_payload_and_actor_before_writing(self, session: AsyncSession, company_id: UUID) -> None:
    sessionmaker = async_sessionmaker(bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")
    with pytest.raises(ValueError, match="actor.label contains PII"):
      await append_processing_history_batch(
        sessionmaker, [base_input(company_id), base_input(company_id, actor={"type": "user", "id": str(uuid4()), "label": "800101-1234"})]
      )
    assert (await session.execute(text("SELECT count(*) FROM processing_history WHERE company_id = :c"), {"c": company_id})).scalar_one() == 0
