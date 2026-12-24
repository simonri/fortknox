"""Port of src/lib/transactions/__tests__/announce-synced.test.ts: api.transactions.announce_synced over stored rows. The reads
are counted on the session, as the TS counted its .in() filters; the bus's emit is mocked, as there."""

from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from api.events.bus import event_bus
from api.models.user import User
from api.tests.tenancy.conftest import make_company
from api.transactions.announce_synced import SYNCED_ROWS_READ_CHUNK, announce_synced_transactions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture
def emit(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  mock = AsyncMock()
  monkeypatch.setattr(event_bus, "emit", mock)
  return mock


@pytest.fixture
def reads(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
  """The ids each read asked for."""
  asked: list[list[str]] = []
  execute = session.execute

  async def recording(statement: Any, params: Any = None, **kwargs: Any) -> Any:
    if isinstance(params, dict) and "ids" in params:
      asked.append(params["ids"])
    return await execute(statement, params, **kwargs)

  monkeypatch.setattr(session, "execute", recording)
  return asked


async def store(session: AsyncSession, company_id: UUID, user: User, count: int) -> list[str]:
  rows = await session.execute(
    text("""
      INSERT INTO transactions (company_id, user_id, currency, amount, date, description, category)
      SELECT :c, :u, 'SEK', -100, '2026-06-01', 'Köp ' || n, 'uncategorized' FROM generate_series(1, :n) AS n
      RETURNING id::text
    """),
    {"c": company_id, "u": user.id, "n": count},
  )
  return list(rows.scalars())


class TestAnnounceSyncedTransactions:
  async def test_reads_a_first_import_of_thousands_of_rows_in_chunks_and_announces_it_once(
    self, session: AsyncSession, company: UUID, user: User, emit: AsyncMock, reads: list[list[str]]
  ) -> None:
    ids = await store(session, company, user, 3450)
    [foreign] = await store(session, await make_company(session, user), user, 1)
    log = Mock()

    announced = await announce_synced_transactions(session, company_id=company, user_id=user.id, transaction_ids=[*ids, foreign], log=log)

    assert SYNCED_ROWS_READ_CHUNK == 200
    assert all(len(read) <= SYNCED_ROWS_READ_CHUNK for read in reads)
    assert [i for read in reads for i in read] == [*ids, foreign]
    # The other company's row is asked for and never read.
    assert announced == 3450
    emit.assert_awaited_once()
    event = emit.await_args.args[0]
    assert event.type == "transaction.synced"
    assert (event.payload.user_id, event.payload.company_id) == (str(user.id), str(company))
    assert {tx["id"] for tx in event.payload.transactions} == set(ids)
    assert len(event.payload.transactions) == 3450
    log.error.assert_not_called()

  async def test_announces_a_small_sync_with_one_read(self, session: AsyncSession, company: UUID, user: User, emit: AsyncMock, reads: list[list[str]]) -> None:
    ids = await store(session, company, user, 2)
    assert await announce_synced_transactions(session, company_id=company, user_id=user.id, transaction_ids=ids, log=Mock()) == 2
    assert reads == [ids]
    emit.assert_awaited_once()

  async def test_logs_a_failed_read_as_an_error_with_its_context_announces_nothing_and_does_not_raise(
    self, session: AsyncSession, company: UUID, user: User, emit: AsyncMock
  ) -> None:
    log = Mock()
    announced = await announce_synced_transactions(
      session, company_id=company, user_id=user.id, transaction_ids=["not-a-uuid"], log=log, context={"connectionId": "conn-1"}
    )
    assert announced == 0
    emit.assert_not_awaited()
    log.error.assert_called_once()
    message, meta = log.error.call_args.args
    assert "not announced" in message
    assert (meta["connectionId"], meta["companyId"], meta["rows"]) == ("conn-1", str(company), 1)
    assert "not-a-uuid" in meta["message"]
    # The transaction survives the refused read.
    assert (await session.execute(text("SELECT 1"))).scalar_one() == 1

  async def test_reads_nothing_and_announces_nothing_for_no_ids_or_when_no_row_comes_back(
    self, session: AsyncSession, company: UUID, user: User, emit: AsyncMock, reads: list[list[str]]
  ) -> None:
    assert await announce_synced_transactions(session, company_id=company, user_id=user.id, transaction_ids=[], log=Mock()) == 0
    assert reads == []
    assert await announce_synced_transactions(session, company_id=company, user_id=user.id, transaction_ids=[str(uuid4())], log=Mock()) == 0
    assert len(reads) == 1
    emit.assert_not_awaited()
