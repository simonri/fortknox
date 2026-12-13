"""Port of src/lib/bookkeeping/__tests__/engine-business-event-link.test.ts (8 cases): posting port step 1, the
engine's business event link.

With the options' businessEvent (createJournalEntry's and createDraftEntry's options, and reverseEntry's) the engine
writes the business_event_entries row right after the draft header and before the lines and commit_journal_entry, so
the voucher number is drawn only after the link. Without it, the engine makes exactly the calls it made before. A
refused link under strict ('abort') cancels the numberless draft and stops; under shadow ('log') and for a missing
table the posting goes ahead.

The TS recorded the writes on a table-keyed mock. Here they reach Postgres: the writes are the INSERT/UPDATE/DELETE
statements the session executed, in order, with commit_journal_entry recorded as one call (its own statements are not
counted, as the RPC was one call). The link names a real business_events row. A refused link is a trigger refusing
the insert (42501); the missing table is a 42P01 refusal (PostgREST's PGRST205 has no Postgres counterpart). The
options are passed in the TS's positions. The link is engine.ts at f55bc8614 (bookkeeping.delta.20, with
business-event-link.ts of bookkeeping.api.14), so the cases that pass an event are behind the pin until that chunk
lands; the two that pass none hold at both pins.
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine, journal_rpc
from api.bookkeeping.service import BookkeepingDatabaseError
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.engine_api05 import seeded
from api.tests.fixtures.pg import Seeded
from api.tests.integrity.test_pg_business_events import insert_event
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LINK = behind_pin("files", "src/lib/bookkeeping/engine.ts", "the engine writes the business event link (posting port step 1)")

_WRITE = re.compile(r"^\s*(INSERT INTO|UPDATE|DELETE FROM)\s+(\w+)", re.IGNORECASE)
_OPS = {"INSERT INTO": "insert", "UPDATE": "update", "DELETE FROM": "delete"}

WITHOUT_EVENT = ["journal_entries.insert", "journal_entry_lines.insert", "rpc:commit_journal_entry.rpc"]
WITH_EVENT = ["journal_entries.insert", "business_event_entries.insert", "journal_entry_lines.insert", "rpc:commit_journal_entry.rpc"]
REFUSED_STRICT = ["journal_entries.insert", "business_event_entries.insert", "journal_entries.update"]


class Recorder:
  """Every statement the session executed (`sql`) and its writes as '<table>.<method>' (`writes`), in order, with
  consecutive writes of one table and method counted once; commit_journal_entry is one 'rpc:commit_journal_entry.rpc'
  write."""

  def __init__(self) -> None:
    self.sql: list[str] = []
    self.writes: list[str] = []
    self.in_rpc = False

  def tables(self) -> list[str]:
    return [sql for sql in self.sql if "business_event_entries" not in sql]


def record(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> Recorder:
  seen = Recorder()
  execute = session.execute

  async def recording(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if not seen.in_rpc:
      sql = str(statement)
      seen.sql.append(sql)
      # One `.insert(rows)` is a statement per row here; the event bus's own log is the TS's mocked eventBus.
      if (match := _WRITE.match(sql)) and match.group(2) != "event_log":
        write = f"{match.group(2)}.{_OPS[match.group(1).upper()]}"
        if not seen.writes or seen.writes[-1] != write:
          seen.writes.append(write)
    return await execute(statement, *args, **kwargs)

  commit = journal_rpc.commit_journal_entry

  async def rpc(*args: Any, **kwargs: Any) -> Any:
    seen.writes.append("rpc:commit_journal_entry.rpc")
    seen.in_rpc = True
    try:
      return await commit(*args, **kwargs)
    finally:
      seen.in_rpc = False

  monkeypatch.setattr(session, "execute", recording)
  monkeypatch.setattr(journal_rpc, "commit_journal_entry", rpc)
  return seen


@contextmanager
def recording(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> Iterator[Recorder]:
  with monkeypatch.context() as m:
    yield record(m, session)


def make_input(s: Seeded) -> dict[str, Any]:
  return {
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": "2026-03-14",
    "description": "Programvarulicens",
    # The TS's bank_transaction source; on Postgres the bank-booking guard wants its bank row, which no link case reads.
    "source_type": "manual",
    "voucher_series": "A",
    "lines": [
      {"account_number": "5420", "debit_amount": 1250, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 1250},
    ],
  }


def link(event_id: UUID, on_failure: str, role: str = "produced") -> dict[str, Any]:
  return {"id": str(event_id), "role": role, "onFailure": on_failure}


async def base(session: AsyncSession) -> tuple[Seeded, UUID]:
  s = await seeded(session, "5420", "1930")
  return s, await insert_event(session, s.company_id)


async def links_of(session: AsyncSession, event_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("SELECT business_event_id, journal_entry_id::text AS journal_entry_id, company_id, role FROM business_event_entries WHERE business_event_id = :e"),
    {"e": event_id},
  )
  return [dict(r) for r in rows.mappings()]


async def status_of(session: AsyncSession, entry_id: str) -> tuple[str, int]:
  row = (await session.execute(text("SELECT status, voucher_number FROM journal_entries WHERE id = CAST(:id AS uuid)"), {"id": entry_id})).one()
  return row[0], row[1]


async def entries_of(session: AsyncSession, s: Seeded) -> list[tuple[str, str, int]]:
  rows = await session.execute(
    text("SELECT id::text, status, voucher_number FROM journal_entries WHERE company_id = :c ORDER BY created_at, id"), {"c": s.company_id}
  )
  return [(r[0], r[1], r[2]) for r in rows]


class TestTheBusinessEventLink:
  async def test_makes_exactly_the_calls_it_made_before_when_no_event_is_passed(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, _ = await base(session)
    with recording(monkeypatch, session) as seen:
      await engine.create_journal_entry(session, s.company_id, s.user_id, make_input(s))
    assert seen.writes == WITHOUT_EVENT
    assert not any("business_event_entries" in sql for sql in seen.sql)

  @LINK
  async def test_writes_the_link_right_after_the_draft_header_before_the_lines_and_before_the_number_is_drawn(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, event_id = await base(session)
    with recording(monkeypatch, session) as seen:
      entry = await engine.create_journal_entry(session, s.company_id, s.user_id, make_input(s), None, None, {"businessEvent": link(event_id, "abort")})
    assert seen.writes == WITH_EVENT
    assert await links_of(session, event_id) == [
      {"business_event_id": event_id, "journal_entry_id": entry["id"], "company_id": s.company_id, "role": "produced"}
    ]
    # Every other statement is the one the engine makes without an event.
    other, _ = await base(session)
    with recording(monkeypatch, session) as plain:
      await engine.create_journal_entry(session, other.company_id, other.user_id, make_input(other))
    assert seen.tables() == plain.tables()

  @LINK
  async def test_shadow_a_refused_link_is_logged_and_the_posting_goes_ahead(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, event_id = await base(session)
    await refuse_writes(session, "business_event_entries")
    with recording(monkeypatch, session) as seen:
      entry = await engine.create_journal_entry(session, s.company_id, s.user_id, make_input(s), None, None, {"businessEvent": link(event_id, "log")})
    assert entry["status"] == "posted"
    assert seen.writes == WITH_EVENT

  @LINK
  async def test_strict_a_refused_link_cancels_the_numberless_draft_and_stops_before_commit_journal_entry(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, event_id = await base(session)
    await refuse_writes(session, "business_event_entries")
    with recording(monkeypatch, session) as seen, pytest.raises(BookkeepingDatabaseError) as failure:
      await engine.create_journal_entry(session, s.company_id, s.user_id, make_input(s), None, None, {"businessEvent": link(event_id, "abort")})
    assert failure.value.operation == "link_business_event"
    assert seen.writes == REFUSED_STRICT
    [(_, status, number)] = await entries_of(session, s)
    assert (status, number) == ("cancelled", 0)

  @LINK
  async def test_strict_a_missing_table_deploy_order_is_skipped_and_the_posting_goes_ahead(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, event_id = await base(session)
    await session.execute(
      text("CREATE FUNCTION missing_table() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'missing' USING ERRCODE = '42P01'; END $$")
    )
    await session.execute(text("CREATE TRIGGER missing_table BEFORE INSERT ON business_event_entries FOR EACH ROW EXECUTE FUNCTION missing_table()"))
    with recording(monkeypatch, session) as seen:
      draft = await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s), {"businessEvent": link(event_id, "abort")})
    assert seen.writes == ["journal_entries.insert", "business_event_entries.insert", "journal_entry_lines.insert"]
    assert await status_of(session, draft["id"]) == ("draft", 0)


class TestReverseEntry:
  async def original(self, session: AsyncSession) -> tuple[Seeded, UUID, str]:
    s, event_id = await base(session)
    entry = await engine.create_journal_entry(session, s.company_id, s.user_id, make_input(s))
    return s, event_id, entry["id"]

  @LINK
  async def test_links_the_storno_draft_before_its_lines_and_before_its_number_with_the_role_given(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, event_id, original = await self.original(session)
    with recording(monkeypatch, session) as seen:
      storno = await engine.reverse_entry(session, s.company_id, s.user_id, original, None, {"businessEvent": link(event_id, "abort", "reversal")})
    assert seen.writes[:4] == WITH_EVENT
    assert await links_of(session, event_id) == [
      {"business_event_id": event_id, "journal_entry_id": storno["id"], "company_id": s.company_id, "role": "reversal"}
    ]

  async def test_makes_no_link_call_without_the_option(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, _, original = await self.original(session)
    with recording(monkeypatch, session) as seen:
      await engine.reverse_entry(session, s.company_id, s.user_id, original)
    assert not any("business_event_entries" in sql for sql in seen.sql)

  @LINK
  async def test_strict_a_refused_link_cancels_the_storno_draft_before_its_number_is_drawn(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, event_id, original = await self.original(session)
    await refuse_writes(session, "business_event_entries")
    with recording(monkeypatch, session) as seen, pytest.raises(BookkeepingDatabaseError):
      await engine.reverse_entry(session, s.company_id, s.user_id, original, None, {"businessEvent": link(event_id, "abort", "reversal")})
    assert seen.writes == REFUSED_STRICT
    assert [(status, number) for entry_id, status, number in await entries_of(session, s) if entry_id != original] == [("cancelled", 0)]
    assert (await status_of(session, original))[0] == "posted"
