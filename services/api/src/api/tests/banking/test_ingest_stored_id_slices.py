"""Port of src/lib/transactions/__tests__/ingest-stored-id-slices.test.ts (7): the Layer-1 reads of ingest
(fetch_stored_external_ids, and the Open Payments re-read's fetch_stored_enrichment_rows) for a large batch.

The TS sent the ids in the GET query string, which the gateway refuses past 8 KB, so it read them in slices and the cases
count the requests. The ids are one bound array here: what a slice boundary could lose is still checked, in one
statement. A read the database refuses raises with its SQLSTATE, so no row of the batch is decided on a partial answer.
"""

from collections.abc import Sequence
from uuid import UUID

import pytest
from api.common.db_error import DatabaseError
from api.models.user import User
from api.tests.banking.ingest_world import failing_statement, statements
from api.transactions.ingest import fetch_stored_enrichment_rows, fetch_stored_external_ids
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BY_EXTERNAL_ID = "external_id = ANY"
STATEMENT_TIMEOUT = "57014"


def feed_id(n: int) -> str:
  """A bank feed's stable id, as the Enable Banking and Open Payments syncs build it."""
  return f"eb_SE4550000000058398257466_2026-11-{10 + n % 20:02d}_{125000 + n}_0"


def uuid_like_id(n: int) -> str:
  return f"00000000-0000-4000-8000-{n:012d}"


@pytest.fixture
def store(session: AsyncSession, company: UUID, user: User):
  async def _store(external_ids: Sequence[str]) -> dict[str, str]:
    """A stored row per id: external_id -> row id."""
    rows = await session.execute(
      text("""
        INSERT INTO transactions (user_id, company_id, date, description, amount, currency, import_source, external_id)
        SELECT :u, :c, DATE '2026-11-10', 'Bankrad', -1, 'SEK', 'open_payments', x FROM unnest(CAST(:ids AS text[])) x
        RETURNING external_id, id
      """),
      {"u": user.id, "c": company, "ids": list(external_ids)},
    )
    return {r.external_id: str(r.id) for r in rows}

  return _store


class TestFetchStoredExternalIds:
  async def test_finds_every_stored_id_of_a_600_row_bank_feed_batch(self, session: AsyncSession, company: UUID, store) -> None:
    ids = [feed_id(i) for i in range(600)]
    stored = await store(ids)

    async with statements(session) as sent:
      found = await fetch_stored_external_ids(session, company, ids)

    assert len(found) == 600
    assert found == stored
    assert len([s for s in sent if BY_EXTERNAL_ID in s]) == 1

  async def test_sends_nothing_for_an_empty_batch(self, session: AsyncSession, company: UUID) -> None:
    async with statements(session) as sent:
      assert await fetch_stored_external_ids(session, company, []) == {}
    assert sent == []

  async def test_reads_ids_no_longer_than_a_uuid_exactly_one_ts_slice_then_one_over(self, session: AsyncSession, company: UUID, store) -> None:
    hundred = [uuid_like_id(i) for i in range(100)]
    await store(hundred)
    assert len(await fetch_stored_external_ids(session, company, hundred)) == 100

    await store([uuid_like_id(100)])
    assert len(await fetch_stored_external_ids(session, company, [*hundred, uuid_like_id(100)])) == 101

  async def test_reads_the_longest_ids_the_v1_api_takes(self, session: AsyncSession, company: UUID, store) -> None:
    ids = [f"byra-feed:{i:04d}:{'x' * 185}" for i in range(120)]
    assert all(len(external_id) == 200 for external_id in ids)
    await store(ids)

    assert len(await fetch_stored_external_ids(session, company, ids)) == 120

  async def test_raises_when_the_ids_cannot_be_read_so_no_row_of_the_batch_is_decided_on_a_partial_answer(
    self, session: AsyncSession, company: UUID, store
  ) -> None:
    ids = [uuid_like_id(i) for i in range(250)]
    await store(ids)

    async with failing_statement(session, BY_EXTERNAL_ID, "canceling statement due to statement timeout", STATEMENT_TIMEOUT):
      with pytest.raises(DatabaseError, match="Stored external_id read failed: canceling statement") as refused:
        await fetch_stored_external_ids(session, company, ids)
    assert refused.value.code == STATEMENT_TIMEOUT


class TestFetchStoredEnrichmentRows:
  async def test_reads_the_stored_rows_of_a_large_re_read(self, session: AsyncSession, company: UUID, store) -> None:
    ids = [feed_id(i) for i in range(300)]
    stored = await store(ids)

    rows = await fetch_stored_enrichment_rows(session, company, ids)

    assert len(rows) == 300
    assert rows[ids[299]]["id"] == stored[ids[299]]

  async def test_raises_when_the_rows_cannot_be_read_ingest_then_leaves_the_re_read_rows_as_stored(self, session: AsyncSession, company: UUID, store) -> None:
    ids = [uuid_like_id(i) for i in range(150)]
    await store(ids)

    async with failing_statement(session, BY_EXTERNAL_ID, "canceling statement due to statement timeout", STATEMENT_TIMEOUT):
      with pytest.raises(DatabaseError) as refused:
        await fetch_stored_enrichment_rows(session, company, ids)
    assert refused.value.code == STATEMENT_TIMEOUT
