"""Database round trips of ledger.api.08 reads with no Accounted case of their own in the chunk: the accumulating
dimensions the year-boundary carry reads (dimension-carry.ts fetchAccumulatingDimensions) and the retag history page
(retag-log.ts listDimensionRetagLog; its route tests are bookkeeping.api.02 and public_api rows). The pure carry
helpers are pinned by tests/parity/ledger/test_parity_dimensions.py."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.accounts.ops import LedgerOperationContext
from api.dimensions.carry import DEFAULT_ACCUMULATING_DIMENSIONS, fetch_accumulating_dimensions
from api.dimensions.retag_log import list_dimension_retag_log
from api.models.user import User
from api.tests.ledger.conftest import insert_dimension
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestFetchAccumulatingDimensions:
  async def test_answers_the_sie_numbers_of_the_dimensions_that_do_not_reset(self, session: AsyncSession, company: UUID) -> None:
    await insert_dimension(session, company, 1, "Kostnadsställe", resets_annually=True)
    await insert_dimension(session, company, 6, "Projekt", resets_annually=False)
    await insert_dimension(session, company, 21, "Kostnadsbärare", resets_annually=False)
    assert await fetch_accumulating_dimensions(session, company) == frozenset({"6", "21"})
    assert frozenset({"6"}) == DEFAULT_ACCUMULATING_DIMENSIONS

  async def test_raises_on_a_read_error_instead_of_answering_an_empty_set(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("ALTER TABLE dimensions RENAME COLUMN resets_annually TO resets_annually_gone"))
    with pytest.raises(RuntimeError, match="^Failed to read the dimension registry: "):
      await fetch_accumulating_dimensions(session, company)


async def log_row(session: AsyncSession, company: UUID, entry: UUID, line: UUID, at: datetime, actor: UUID | None) -> UUID:
  row_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO dimension_retag_log (id, company_id, journal_entry_id, line_id, old_dimensions, new_dimensions, actor, reason, created_at)
      VALUES (:id, :c, :e, :l, CAST(:old AS jsonb), CAST(:new AS jsonb), :a, 'Fel projekt', :at)
    """),
    {"id": row_id, "c": company, "e": entry, "l": line, "old": json.dumps({"6": "P1"}), "new": json.dumps({"6": "P2"}), "a": actor, "at": at},
  )
  return row_id


class TestListDimensionRetagLog:
  async def _seed(self, session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
    entry, other_entry, line = uuid4(), uuid4(), uuid4()
    t0 = datetime(2026, 9, 1, 12, tzinfo=UTC)
    ids = [
      await log_row(session, company, entry, line, t0, user.id),
      await log_row(session, company, entry, uuid4(), t0 + timedelta(minutes=1), None),
      await log_row(session, company, other_entry, uuid4(), t0 + timedelta(minutes=2), user.id),
    ]
    return {"entry": entry, "line": line, "ids": ids}

  def _ctx(self, session: AsyncSession, company: UUID) -> LedgerOperationContext:
    return LedgerOperationContext(session=session, company_id=company, log=structlog.get_logger("test"))

  async def test_pages_the_company_history_newest_first_with_the_exact_total(self, session: AsyncSession, company: UUID, user: User) -> None:
    seeded = await self._seed(session, company, user)
    first = await list_dimension_retag_log(self._ctx(session, company), {"limit": 2, "offset": 0})
    assert first.ok is True
    page = first.data
    assert [e["retag_log_id"] for e in page["entries"]] == [seeded["ids"][2], seeded["ids"][1]]
    assert (page["count"], page["total_count"], page["has_more"], page["next_offset"]) == (2, 3, True, 2)
    assert list(page["entries"][0]) == ["retag_log_id", "journal_entry_id", "line_id", "old_dimensions", "new_dimensions", "actor", "reason", "created_at"]
    assert page["entries"][0]["old_dimensions"] == {"6": "P1"}

    last = (await list_dimension_retag_log(self._ctx(session, company), {"limit": 2, "offset": 2})).data
    assert [e["retag_log_id"] for e in last["entries"]] == [seeded["ids"][0]]
    assert (last["count"], last["total_count"], last["has_more"]) == (1, 3, False)
    assert "next_offset" not in last

  async def test_filters_by_entry_and_by_line_inside_the_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    seeded = await self._seed(session, company, user)
    by_entry = (await list_dimension_retag_log(self._ctx(session, company), {"journal_entry_id": str(seeded["entry"]), "limit": 50, "offset": 0})).data
    assert [e["retag_log_id"] for e in by_entry["entries"]] == [seeded["ids"][1], seeded["ids"][0]]
    by_line = (await list_dimension_retag_log(self._ctx(session, company), {"line_id": str(seeded["line"]), "limit": 50, "offset": 0})).data
    assert [e["retag_log_id"] for e in by_line["entries"]] == [seeded["ids"][0]]
    other_company = (await list_dimension_retag_log(self._ctx(session, uuid4()), {"limit": 50, "offset": 0})).data
    assert (other_company["entries"], other_company["total_count"], other_company["has_more"]) == ([], 0, False)

  async def test_an_offset_past_the_total_is_a_read_error_as_postgrest_answered_it(self, session: AsyncSession, company: UUID, user: User) -> None:
    await self._seed(session, company, user)
    at_end = await list_dimension_retag_log(self._ctx(session, company), {"limit": 10, "offset": 3})
    assert at_end.ok is True
    assert (at_end.data["entries"], at_end.data["total_count"], at_end.data["has_more"]) == ([], 3, False)
    past = await list_dimension_retag_log(self._ctx(session, company), {"limit": 10, "offset": 4})
    assert (past.ok, past.code) == (False, "UNKNOWN_ERROR")
