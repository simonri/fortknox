"""Port of tests/pg/rattelse-actor-names.pg.test.ts (migration 20261123180000_rattelse_actor_names).

Who corrected a company's entries stays named after the account is deleted. erase_user_personal_data copies the
person's name and e-mail into rattelse_actor_names, one row per company whose entries they corrected, until the
bevarandetid of the latest fiscal year holding one of those corrections has ended (BFL 5 kap. 5 §, 7 kap. 2 §); a daily
job (the pg_cron job, here the bookkeeping.delete_expired_rattelse_actor_names actor) deletes the row after that.

Not ported (1 of 7): "is read by the service role only, and written by no API role". Fortknox has one login role, so
there are no grants to read; the table is CompanyScoped (tests/tenancy).
"""

from collections.abc import Mapping
from datetime import UTC, date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import jobs as bookkeeping_jobs
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_company,
  insert_company_member,
  insert_fiscal_period,
  insert_lines,
  insert_posted_journal_entry,
  insert_user,
  post,
  scalar,
)
from api.worker import scheduler_middleware
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

STORNO_LINES = (Line("3001", debit_amount=1000), Line("1510", credit_amount=1000))


async def named_person(session: AsyncSession, full_name: str | None, email: str | None) -> UUID:
  user_id = await insert_user(session)
  await session.execute(
    text("""
      INSERT INTO profiles (id, email, full_name) VALUES (:u, :email, :name)
      ON CONFLICT (id) DO UPDATE SET email = EXCLUDED.email, full_name = EXCLUDED.full_name
    """),
    {"u": user_id, "email": email, "name": full_name},
  )
  return user_id


async def company_with_year(session: AsyncSession, start: date = date(2026, 1, 1), end: date = date(2026, 12, 31)) -> Seeded:
  owner_id = await insert_user(session)
  company_id = await insert_company(session, owner_id)
  await insert_company_member(session, company_id, owner_id, "owner")
  period_id = await insert_fiscal_period(session, owner_id, company_id, period_start=start, period_end=end, name=f"{start}/{end}")
  return Seeded(owner_id, company_id, period_id)


async def strike_line(session: AsyncSession, company_id: UUID, entry_id: UUID, actor: UUID) -> None:
  """An inline rättelse: the log row names the person who made it."""
  await session.execute(
    text("INSERT INTO journal_entry_rattelse_log (company_id, journal_entry_id, rattelse_type, actor) VALUES (:c, :e, 'lines', :a)"),
    {"c": company_id, "e": entry_id, "a": actor},
  )


async def storno(
  session: AsyncSession,
  s: Seeded,
  *,
  number: int,
  author_id: UUID,
  entry_date: date = date(2026, 6, 1),
  reverses_id: UUID | None = None,
  correction_of_id: UUID | None = None,
  posted_by: UUID | None = None,
  draft: bool = False,
) -> UUID:
  """A storno verifikat (a reversal or a correcting entry) by author_id. With posted_by it is posted in that person's
  context, which stamps committed_by; with draft it is never posted."""
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries
        (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status,
         reverses_id, correction_of_id)
      VALUES (:id, :u, :c, :fp, :number, 'A', :day, 'Rättelse', 'manual', 'draft', :reverses, :corrects)
    """),
    {
      "id": entry_id,
      "u": author_id,
      "c": s.company_id,
      "fp": s.fiscal_period_id,
      "number": number,
      "day": entry_date,
      "reverses": reverses_id,
      "corrects": correction_of_id,
    },
  )
  await insert_lines(session, entry_id, STORNO_LINES)
  if draft:
    return entry_id
  if posted_by is None:
    await post(session, entry_id)
  else:
    async with as_user(session, posted_by, s.company_id):
      await post(session, entry_id)
    assert await scalar(session, "SELECT committed_by FROM journal_entries WHERE id = :id", id=entry_id) == posted_by
  return entry_id


async def erase(session: AsyncSession, user_id: UUID) -> None:
  await session.execute(text("SELECT erase_user_personal_data(:u)"), {"u": user_id})


async def kept_names(session: AsyncSession, user_id: UUID) -> list[Mapping[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT company_id, full_name, email, retention_expires_at::text AS expires
        FROM rattelse_actor_names WHERE user_id = :u ORDER BY expires, company_id
    """),
    {"u": user_id},
  )
  return [dict(row) for row in rows.mappings()]


class TestNamesOfWhoCorrectedEntriesAfterTheAccountIsDeleted:
  async def test_keeps_the_name_of_a_person_who_struck_a_line_until_the_bevarandetid_of_that_year_has_ended(self, session: AsyncSession) -> None:
    s = await company_with_year(session)
    anna = await named_person(session, "Anna Andersson", "anna@example.se")
    await insert_company_member(session, s.company_id, anna, "member")
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
    await strike_line(session, s.company_id, entry_id, anna)

    await erase(session, anna)

    # Fiscal year ends 2026-12-31: kept through 2033, gone on 1 January 2034.
    assert await kept_names(session, anna) == [{"company_id": s.company_id, "full_name": "Anna Andersson", "email": "anna@example.se", "expires": "2034-01-01"}]
    # The profile itself is still cleared, and so is the membership.
    profile = (await session.execute(text("SELECT full_name, email FROM profiles WHERE id = :u"), {"u": anna})).one()
    assert tuple(profile) == (None, None)
    assert await scalar(session, "SELECT count(*) FROM company_members WHERE user_id = :u", u=anna) == 0

  async def test_counts_from_the_latest_fiscal_year_holding_a_correction_a_broken_year_from_the_calendar_year_it_ends_in(self, session: AsyncSession) -> None:
    s = await company_with_year(session, date(2025, 7, 1), date(2026, 6, 30))
    second = await insert_fiscal_period(session, s.user_id, s.company_id, period_start=date(2026, 7, 1), period_end=date(2027, 6, 30), name="2026/2027")
    bo = await named_person(session, "Bo Berg", None)
    original = await insert_posted_journal_entry(session, s, voucher_number=1, entry_date=date(2026, 3, 1))
    await storno(session, s, number=2, author_id=bo, entry_date=date(2026, 3, 1), reverses_id=original)
    later = await insert_posted_journal_entry(session, s, voucher_number=1, fiscal_period_id=second, entry_date=date(2026, 9, 1))
    await strike_line(session, s.company_id, later, bo)

    await erase(session, bo)

    # The latest year ends 2027-06-30: kept through 2034, gone on 1 January 2035.
    assert await kept_names(session, bo) == [{"company_id": s.company_id, "full_name": "Bo Berg", "email": None, "expires": "2035-01-01"}]

  async def test_keeps_the_names_of_whoever_reversed_an_entry_and_whoever_posted_a_correcting_verifikat(self, session: AsyncSession) -> None:
    s = await company_with_year(session)
    reverser = await named_person(session, "Cecilia Carlsson", "cecilia@example.se")
    author = await named_person(session, "David Dahl", "david@example.se")
    poster = await named_person(session, "Eva Ek", "eva@example.se")
    await insert_company_member(session, s.company_id, poster, "member")
    first = await insert_posted_journal_entry(session, s, voucher_number=1)
    second = await insert_posted_journal_entry(session, s, voucher_number=2)
    await storno(session, s, number=3, author_id=reverser, reverses_id=first)
    await storno(session, s, number=4, author_id=author, correction_of_id=second, posted_by=poster)

    for person in (reverser, author, poster):
      await erase(session, person)

    assert [r["full_name"] for r in await kept_names(session, reverser)] == ["Cecilia Carlsson"]
    assert [r["full_name"] for r in await kept_names(session, author)] == ["David Dahl"]
    assert [r["full_name"] for r in await kept_names(session, poster)] == ["Eva Ek"]

  async def test_keeps_nothing_for_a_person_who_only_booked_or_whose_correction_never_left_draft(self, session: AsyncSession) -> None:
    s = await company_with_year(session)
    fia = await named_person(session, "Fia Fors", "fia@example.se")
    await insert_company_member(session, s.company_id, fia, "member")
    booked = await insert_posted_journal_entry(session, s, voucher_number=1, user_id=fia)
    await storno(session, s, number=0, author_id=fia, reverses_id=booked, draft=True)

    await erase(session, fia)

    assert await kept_names(session, fia) == []

  async def test_keeps_one_row_per_company_and_erasing_again_changes_nothing(self, session: AsyncSession) -> None:
    a = await company_with_year(session)
    b = await company_with_year(session, date(2027, 1, 1), date(2027, 12, 31))
    gustav = await named_person(session, "Gustav Gran", "gustav@example.se")
    await strike_line(session, a.company_id, await insert_posted_journal_entry(session, a, voucher_number=1), gustav)
    await strike_line(session, b.company_id, await insert_posted_journal_entry(session, b, voucher_number=1, entry_date=date(2027, 2, 1)), gustav)

    await erase(session, gustav)
    first = await kept_names(session, gustav)
    await erase(session, gustav)

    assert [(r["company_id"], r["expires"]) for r in first] == [(a.company_id, "2034-01-01"), (b.company_id, "2035-01-01")]
    assert await kept_names(session, gustav) == first

  async def test_deletes_a_kept_name_daily_once_its_bevarandetid_has_ended_not_before(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await company_with_year(session)
    due = await named_person(session, None, "due@example.se")
    not_yet = await named_person(session, None, "not-yet@example.se")
    await session.execute(
      text("""
        INSERT INTO rattelse_actor_names (company_id, user_id, email, retention_expires_at)
        VALUES (:c, :due, 'due@example.se', stockholm_today()), (:c, :not_yet, 'not-yet@example.se', stockholm_today() + 1)
      """),
      {"c": s.company_id, "due": due, "not_yet": not_yet},
    )

    class SessionContext:
      async def __aenter__(self) -> AsyncSession:
        return session

      async def __aexit__(self, *args: Any) -> None:
        return None

    monkeypatch.setattr(bookkeeping_jobs, "AsyncSessionMaker", SessionContext)
    monkeypatch.setattr(session, "commit", session.flush)
    deleted = await bookkeeping_jobs.expire_rattelse_actor_names()

    assert deleted >= 1
    assert await kept_names(session, due) == []
    assert [r["email"] for r in await kept_names(session, not_yet)] == ["not-yet@example.se"]

    name = "bookkeeping.delete_expired_rattelse_actor_names"
    [trigger] = [trigger for fn, trigger in scheduler_middleware.cron_triggers if fn.__self__.actor_name == name]
    assert {f.name: str(f) for f in trigger.fields if not f.is_default} == {"minute": "45", "hour": "3", "day": "*", "month": "*", "day_of_week": "*"}
    assert trigger.timezone == UTC
