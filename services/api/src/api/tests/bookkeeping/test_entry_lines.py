"""Port of src/lib/bookkeeping/__tests__/entry-lines.test.ts (15 cases): fetchEntryLines, fetchLinesByEntryIds and
fetchEntriesWithAccountLines (api.bookkeeping.entry_lines).

The TS recorded the PostgREST chains a queued mock saw. Here entries and lines are real rows; the query shape the TS
asserted (chunk sizes, forced columns, the id order) is read off the SQL the helper sends, through a spy on the
chunk reader and on the session. A query error is a real one (a filter on a column that does not exist).

fetchEntriesWithAccountLines is new at f55bc8614 (entry-lines.ts, bookkeeping.delta.20): its cases read it off the
module by name and are strict xfails behind that pin. It calls get_entries_with_account_lines, ported to Python
(api.common.gl_lines): the function always exists, so the TS case that answers null for a database without it
(PGRST202, 42883, 42501) has no counterpart.
"""

from datetime import date
from typing import Any

import pytest
from api.bookkeeping import entry_lines
from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_entry_lines, fetch_lines_by_entry_ids
from api.common import gl_lines
from api.common.db_error import DatabaseError, db_error
from api.tests.bookkeeping.engine_api05 import count_statements
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_lines, insert_posted_journal_entry, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def posted_entries(session: AsyncSession, s: Seeded, count: int) -> list[str]:
  ids = []
  for number in range(1, count + 1):
    ids.append(str(await insert_posted_journal_entry(session, s, voucher_number=number, lines=(Line("1930", debit_amount=10), Line("3001", credit_amount=10)))))
  return ids


def company(s: Seeded) -> Any:
  return lambda q: q.eq("company_id", s.company_id)


def chunk_spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], str]]:
  seen: list[tuple[list[str], str]] = []
  real = entry_lines._fetch_line_chunk

  async def spy(session: AsyncSession, chunk: list[str], select: str, filter_lines: Any) -> Any:
    seen.append((list(chunk), select))
    return await real(session, chunk, select, filter_lines)

  monkeypatch.setattr(entry_lines, "_fetch_line_chunk", spy)
  return seen


class TestFetchEntryLines:
  async def test_returns_empty_without_querying_lines_when_no_entries_match(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    statements = count_statements(monkeypatch, session)
    lines = await fetch_entry_lines(session, line_columns="id, account_number, debit_amount, credit_amount", filter_entries=company(s))
    assert lines == []
    # Only the entries query ran: no journal_entry_lines round-trip.
    assert all("journal_entry_lines" not in sql for sql in statements.sql)
    assert any("FROM journal_entries" in sql for sql in statements.sql)

  async def test_chunks_line_fetches_at_100_entry_ids_per_in_query(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    await posted_entries(session, s, 250)
    seen = chunk_spy(monkeypatch)
    lines = await fetch_entry_lines(session, line_columns="id, account_number", filter_entries=company(s))
    assert len(lines) == 500
    assert [len(chunk) for chunk, _ in seen] == [100, 100, 50]

  async def test_reattaches_the_parent_entry_under_journal_entries_by_default(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    first, second = await posted_entries(session, s, 2)
    lines = await fetch_entry_lines(session, entry_columns="id, entry_date, voucher_number", line_columns="id, account_number", filter_entries=company(s))
    assert len(lines) == 4
    by_entry = {line["journal_entries"]["id"]: line["journal_entries"] for line in lines}
    assert by_entry[first] == {"id": first, "entry_date": "2026-06-01", "voucher_number": 1}
    assert by_entry[second]["voucher_number"] == 2
    assert all(line["journal_entries"]["id"] == line["journal_entry_id"] for line in lines)

  async def test_reattaches_under_a_custom_key_for_aliased_embeds(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    (entry,) = await posted_entries(session, s, 1)
    lines = await fetch_entry_lines(session, entry_columns="id, entry_date", line_columns="id", filter_entries=company(s), attach_entries_as="journal_entry")
    assert lines[0]["journal_entry"] == {"id": entry, "entry_date": "2026-06-01"}
    assert "journal_entries" not in lines[0]

  async def test_skips_reattachment_when_attach_entries_as_is_none(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await posted_entries(session, s, 1)
    lines = await fetch_entry_lines(session, line_columns="id", filter_entries=company(s), attach_entries_as=None)
    assert "journal_entries" not in lines[0]

  async def test_applies_filter_lines_to_every_chunk_query(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await posted_entries(session, s, 150)
    calls: list[EntryLinesQuery] = []

    def filter_lines(q: EntryLinesQuery) -> EntryLinesQuery:
      calls.append(q)
      return q.eq("account_number", "1930")

    lines = await fetch_entry_lines(session, line_columns="id, account_number", filter_entries=company(s), filter_lines=filter_lines)
    # 150 entries -> 2 chunks -> filterLines once per chunk.
    assert len(calls) == 2
    assert {line["account_number"] for line in lines} == {"1930"}
    assert len(lines) == 150

  async def test_forces_id_and_journal_entry_id_into_the_selects(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    await posted_entries(session, s, 1)
    statements = count_statements(monkeypatch, session)
    lines = await fetch_entry_lines(session, entry_columns="entry_date", line_columns="account_number", filter_entries=company(s))
    entry_sql = next(sql for sql in statements.sql if "FROM journal_entries" in sql)
    line_sql = next(sql for sql in statements.sql if "FROM journal_entry_lines" in sql)
    assert "id" in [c.strip() for c in entry_sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")]
    line_columns = [c.strip() for c in line_sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")]
    assert "id" in line_columns
    assert "journal_entry_id" in line_columns
    # Both queries page on a stable unique order (fetch-all.ts invariant).
    assert "ORDER BY id ASC" in entry_sql
    assert "ORDER BY id ASC" in line_sql
    assert set(lines[0]) == {"account_number", "id", "journal_entry_id", "journal_entries"}

  async def test_propagates_entry_query_errors(self, session: AsyncSession) -> None:
    with pytest.raises(DatabaseError, match="no_such_column"):
      await fetch_entry_lines(session, line_columns="id", filter_entries=lambda q: q.where("no_such_column = 1"))


class TestSettingsSignalForm:
  """api.bookkeeping.service.fetch_entry_lines, the keyword form the settings signals call (ku-signal,
  eu-trade-signal): not a TS case of its own; it pins the filters those routes pass through."""

  async def test_filters_on_company_status_since_and_accounts(self, session: AsyncSession) -> None:
    from api.bookkeeping import service

    s = await seed_company(session)
    other = await seed_company(session)
    posted = await insert_posted_journal_entry(session, s, voucher_number=1, lines=(Line("2898", debit_amount=10), Line("1930", credit_amount=10)))
    reversed_ = await insert_posted_journal_entry(session, s, voucher_number=2, lines=(Line("2898", debit_amount=20), Line("1930", credit_amount=20)))
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": reversed_})
    early = await insert_posted_journal_entry(
      session, s, voucher_number=3, entry_date=date(2026, 1, 15), lines=(Line("2898", debit_amount=30), Line("1930", credit_amount=30))
    )
    draft = await insert_draft_journal_entry(session, s)
    await insert_lines(session, draft, (Line("2898", debit_amount=40), Line("1930", credit_amount=40)))
    cancelled = await insert_draft_journal_entry(session, s)
    await insert_lines(session, cancelled, (Line("2898", debit_amount=50), Line("1930", credit_amount=50)))
    await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id"), {"id": cancelled})
    await insert_posted_journal_entry(session, other, voucher_number=1, lines=(Line("2898", debit_amount=60), Line("1930", credit_amount=60)))

    lines = await service.fetch_entry_lines(session, company_id=s.company_id, statuses=["posted", "reversed"], since="2026-03-01", account_numbers=["2898"])
    assert sorted((line["journal_entry_id"], line["account_number"]) for line in lines) == sorted([(str(posted), "2898"), (str(reversed_), "2898")])
    assert str(early) not in {line["journal_entry_id"] for line in lines}


class TestFetchLinesByEntryIds:
  async def test_returns_empty_for_an_empty_id_list_without_querying(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    statements = count_statements(monkeypatch, session)
    assert await fetch_lines_by_entry_ids(session, [], "id, account_number") == []
    assert statements.sql == []

  async def test_sorts_lines_by_id_ascending_across_chunks(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entries = await posted_entries(session, s, 150)
    # Lines whose ids run against the chunk order: the last chunk holds the smallest id.
    extra = await insert_draft_journal_entry(session, s)
    await insert_lines(session, extra, (Line("1930", debit_amount=1), Line("3001", credit_amount=1)))
    await session.execute(
      text("UPDATE journal_entry_lines SET id = CAST('00000000-0000-4000-8000-000000000001' AS uuid) WHERE journal_entry_id = :e AND account_number = '1930'"),
      {"e": extra},
    )
    lines = await fetch_lines_by_entry_ids(session, [*entries, str(extra)], "id")
    ids = [line["id"] for line in lines]
    assert ids == sorted(ids)
    assert ids[0] == "00000000-0000-4000-8000-000000000001"
    assert len(ids) == 302

  async def test_propagates_line_query_errors(self, session: AsyncSession) -> None:
    with pytest.raises(DatabaseError, match="invalid input syntax for type uuid"):
      await fetch_lines_by_entry_ids(session, ["entry-1"], "id")


ENTRY_LINES_HEAD = behind_pin("files", "src/lib/bookkeeping/entry-lines.ts", "fetchEntriesWithAccountLines")
ACCOUNT_LINES_OPTIONS: dict[str, Any] = {
  "start": date(2026, 9, 1),
  "end": date(2026, 9, 30),
  "accounts": ["3308", "3108"],
  "statuses": ["posted", "reversed"],
  "all_lines": False,
}


def fetch_entries_with_account_lines() -> Any:
  return entry_lines.fetch_entries_with_account_lines  # type: ignore[attr-defined]


@ENTRY_LINES_HEAD
class TestFetchEntriesWithAccountLines:
  async def test_reads_the_verifikat_in_one_get_entries_with_account_lines_call(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    entry = await insert_posted_journal_entry(
      session, s, voucher_number=1, entry_date=date(2026, 9, 15), lines=(Line("1510", debit_amount=100), Line("3308", credit_amount=100))
    )
    calls: list[tuple[Any, ...]] = []
    real = gl_lines.get_entries_with_account_lines

    async def spy(*args: Any) -> Any:
      calls.append(args[1:])
      return await real(*args)

    monkeypatch.setattr(gl_lines, "get_entries_with_account_lines", spy)
    monkeypatch.setattr(entry_lines, "get_entries_with_account_lines", spy, raising=False)
    rows = await fetch_entries_with_account_lines()(session, s.company_id, **ACCOUNT_LINES_OPTIONS)
    assert [row["id"] for row in rows] == [str(entry)]
    assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in rows[0]["lines"]] == [("3308", 0, 100)]
    assert calls == [(s.company_id, date(2026, 9, 1), date(2026, 9, 30), ["3308", "3108"], ["posted", "reversed"], False)]

  async def test_answers_an_empty_list_for_a_period_without_such_verifikat(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await fetch_entries_with_account_lines()(session, s.company_id, **ACCOUNT_LINES_OPTIONS) == []

  async def test_throws_any_other_error(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)

    async def timeout(*args: Any) -> Any:
      del args
      raise db_error({"code": "57014", "message": "statement timeout"}, None)

    monkeypatch.setattr(gl_lines, "get_entries_with_account_lines", timeout)
    monkeypatch.setattr(entry_lines, "get_entries_with_account_lines", timeout, raising=False)
    with pytest.raises(DatabaseError, match="statement timeout"):
      await fetch_entries_with_account_lines()(session, s.company_id, **ACCOUNT_LINES_OPTIONS)
