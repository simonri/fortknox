"""Ports of tests/pg/redate-fiscal-period.pg.test.ts (26 cases) and tests/pg/redate-fiscal-period-ink3.pg.test.ts (2
cases, 3 runs): redate_fiscal_period against real rows and the kept triggers.

The TS's two doors (service role naming p_user_id, an end-user session) are one function here whose `user_id` is the
caller the route authenticated, so "a session acts as itself" is the outsider passed as that caller. Dropped: the case
on EXECUTE grants (a Python function has none).
"""

from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.fiscal_period_redate import redate_fiscal_period
from api.tests.banking.pg_world import subset
from api.tests.fixtures.pg import (
  Seeded,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_posted_journal_entry,
  insert_user,
  refused,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def seed_first_year(session: AsyncSession, *, entity_type: str = "aktiebolag", start: date = date(2025, 4, 24), end: date = date(2026, 8, 31)) -> Seeded:
  """The crm#1010 shape: an AB whose first year was recorded one day late."""
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type=entity_type)
  await insert_company_member(session, company_id, user_id, "owner")
  period_id = await insert_fiscal_period(session, user_id, company_id, period_start=start, period_end=end, name="Räkenskapsår 2025/2026")
  return Seeded(user_id, company_id, period_id)


async def add_year(session: AsyncSession, year: Seeded, start: date, end: date, name: str = "Räkenskapsår 2026/2027") -> Seeded:
  return Seeded(
    year.user_id, year.company_id, await insert_fiscal_period(session, year.user_id, year.company_id, period_start=start, period_end=end, name=name)
  )


async def post(session: AsyncSession, year: Seeded, entry_date: str, number: int, source_type: str = "manual") -> UUID:
  return await insert_posted_journal_entry(session, year, entry_date=date.fromisoformat(entry_date), voucher_number=number, source_type=source_type)


ACTOR_OF_YEAR: Any = object()


async def redate(
  session: AsyncSession, year: Seeded, start: str | None, end: str | None, *, actor: Any = ACTOR_OF_YEAR, name: str | None = None, dry_run: bool = False
) -> dict[str, Any]:
  return await redate_fiscal_period(
    session,
    year.company_id,
    year.fiscal_period_id,
    date.fromisoformat(start) if start else None,
    date.fromisoformat(end) if end else None,
    name,
    dry_run,
    year.user_id if actor is ACTOR_OF_YEAR else actor,
  )


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def dates(session: AsyncSession, year: Seeded) -> tuple[str, str, str]:
  row = (await session.execute(text("SELECT period_start::text, period_end::text, name FROM fiscal_periods WHERE id = :p"), {"p": year.fiscal_period_id})).one()
  return row[0], row[1], row[2]


async def entries_snapshot(session: AsyncSession, company_id: UUID) -> list[Any]:
  sql = """
    SELECT id, entry_date::text, voucher_series, voucher_number, status, fiscal_period_id, updated_at
      FROM journal_entries WHERE company_id = :c ORDER BY id
  """
  return list((await session.execute(text(sql), {"c": company_id})).all())


async def audited_starts(session: AsyncSession, year: Seeded) -> list[tuple[str, str]]:
  """The behandlingshistorik rows that moved the year's start."""
  sql = """
    SELECT old_state->>'period_start', new_state->>'period_start' FROM audit_log
     WHERE table_name = 'fiscal_periods' AND record_id = :p AND action = 'UPDATE'
       AND old_state->>'period_start' IS DISTINCT FROM new_state->>'period_start'
  """
  return [(r[0], r[1]) for r in (await session.execute(text(sql), {"p": year.fiscal_period_id})).all()]


async def lock_through(session: AsyncSession, year: Seeded, day: date) -> None:
  await run(
    session,
    "INSERT INTO company_settings (user_id, company_id, bookkeeping_locked_through) VALUES (:u, :c, :d)",
    u=year.user_id,
    c=year.company_id,
    d=day,
  )


async def file_deadline(session: AsyncSession, year: Seeded, kind: str, status: str = "submitted") -> None:
  await run(
    session,
    """
      INSERT INTO deadlines (company_id, user_id, title, due_date, deadline_type, tax_deadline_type, tax_period, status)
      VALUES (:c, :u, 'Deklaration 2025/2026', '2027-04-01', 'tax', :kind, '2025/2026', :status)
    """,
    c=year.company_id,
    u=year.user_id,
    kind=kind,
    status=status,
  )


def codes(result: dict[str, Any]) -> list[str]:
  return [b["code"] for b in result.get("blockers", [])]


class TestTheCrm1010Correction:
  async def test_moves_the_start_one_day_earlier_while_the_posted_verifikat_stay_untouched(self, session: AsyncSession) -> None:
    year = await seed_first_year(session)
    await post(session, year, "2025-04-24", 1)
    await post(session, year, "2025-05-02", 2)
    await post(session, year, "2026-08-15", 3)
    before = await entries_snapshot(session, year.company_id)

    result = await redate(session, year, "2025-04-23", "2026-08-31")

    assert subset(
      result,
      {
        "ok": True,
        "changed": True,
        "period": {"period_start": "2025-04-23", "period_end": "2026-08-31"},
        "previous": {"period_start": "2025-04-24", "period_end": "2026-08-31"},
      },
    )
    assert (await dates(session, year))[:2] == ("2025-04-23", "2026-08-31")
    assert await entries_snapshot(session, year.company_id) == before
    assert await audited_starts(session, year) == [("2025-04-24", "2025-04-23")]

  async def test_a_dry_run_answers_the_same_verdict_and_writes_nothing(self, session: AsyncSession) -> None:
    year = await seed_first_year(session)
    await post(session, year, "2025-04-24", 1)
    result = await redate(session, year, "2025-04-23", None, dry_run=True)
    assert subset(result, {"ok": True, "changed": True, "dry_run": True})
    assert (await dates(session, year))[0] == "2025-04-24"
    assert await audited_starts(session, year) == []

  async def test_moves_the_end_as_well_when_nothing_is_booked_after_the_new_end_and_renames_atomically(self, session: AsyncSession) -> None:
    year = await seed_first_year(session)
    await post(session, year, "2025-04-24", 1)
    await post(session, year, "2026-05-31", 2)
    result = await redate(session, year, "2025-04-23", "2026-06-30", name="Räkenskapsår 2025/2026 (förkortat)")
    assert result["ok"] is True
    assert await dates(session, year) == ("2025-04-23", "2026-06-30", "Räkenskapsår 2025/2026 (förkortat)")

  async def test_still_moves_the_first_year_start_when_a_following_year_exists(self, session: AsyncSession) -> None:
    year = await seed_first_year(session)
    await post(session, year, "2025-04-24", 1)
    await add_year(session, year, date(2026, 9, 1), date(2027, 8, 31))
    assert (await redate(session, year, "2025-04-23", "2026-08-31"))["ok"] is True


class TestRefusalsNameWhatBlocks:
  async def test_refuses_a_start_that_would_leave_a_posted_verifikat_outside_and_names_it(self, session: AsyncSession) -> None:
    year = await seed_first_year(session)
    await post(session, year, "2025-04-24", 1)
    await post(session, year, "2025-05-02", 2)
    result = await redate(session, year, "2025-05-01", None)
    assert subset(result, {"ok": False, "code": "FISCAL_PERIOD_DATES_BLOCKED"})
    assert result["blockers"] == [
      {
        "code": "entries_outside",
        "message_sv": "En bokförd verifikation ligger utanför de nya datumen: A1 (2025-04-24).",
        "count": 1,
        "first_date": "2025-04-24",
        "last_date": "2025-04-24",
      }
    ]
    assert (await dates(session, year))[0] == "2025-04-24"

  async def test_names_the_first_five_of_more_verifikat(self, session: AsyncSession) -> None:
    # Not in the TS: the plural sentence and its cut-off.
    year = await seed_first_year(session)
    for number in range(1, 7):
      await post(session, year, f"2025-04-{23 + number}", number)
    [entries] = (await redate(session, year, "2025-05-01", None))["blockers"]
    listed = ", ".join(f"A{n} (2025-04-{23 + n})" for n in range(1, 6))
    assert entries["message_sv"] == f"6 bokförda verifikationer ligger utanför de nya datumen: {listed} med flera."

  async def test_refuses_an_end_before_the_last_verifikat_a_reversed_one_included(self, session: AsyncSession) -> None:
    year = await seed_first_year(session)
    late = await post(session, year, "2026-08-15", 1)
    await run(session, "UPDATE journal_entries SET status = 'reversed' WHERE id = :id", id=late)
    assert codes(await redate(session, year, None, "2026-07-31")) == ["entries_outside"]
    assert (await dates(session, year))[1] == "2026-08-31"

  async def test_refuses_when_a_draft_would_fall_outside_the_new_dates(self, session: AsyncSession) -> None:
    year = await seed_first_year(session)
    await insert_draft_journal_entry(session, year, entry_date=date(2025, 4, 24))
    result = await redate(session, year, "2025-05-01", None)
    assert codes(result) == ["drafts_outside"]
    assert result["blockers"][0]["message_sv"].startswith("Ett utkast ligger utanför de nya datumen")

  async def test_refuses_moving_the_start_away_from_posted_opening_balances_but_lets_the_end_move(self, session: AsyncSession) -> None:
    year = await seed_first_year(session)
    await post(session, year, "2025-04-24", 1, "opening_balance")
    start = await redate(session, year, "2025-04-23", None)
    assert codes(start) == ["opening_balance"]
    assert "A1 (2025-04-24)" in start["blockers"][0]["message_sv"]
    assert (await redate(session, year, None, "2026-06-30"))["ok"] is True

  async def test_refuses_a_locked_year_and_a_closed_year(self, session: AsyncSession) -> None:
    # The first-year start correction inside its month is the only move a locked or closed year allows.
    locked = await seed_first_year(session)
    await run(session, "UPDATE fiscal_periods SET locked_at = now() WHERE id = :p", p=locked.fiscal_period_id)
    assert "period_locked" in codes(await redate(session, locked, None, "2026-07-31"))
    assert "period_locked" in codes(await redate(session, locked, "2025-03-31", None))

    closed = await seed_first_year(session)
    await run(session, "UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p", p=closed.fiscal_period_id)
    assert "period_closed" in codes(await redate(session, closed, None, "2026-07-31"))
    assert "period_closed" in codes(await redate(session, closed, "2025-03-31", None))

  async def test_refuses_when_the_company_lock_date_reaches_a_changed_day_not_otherwise(self, session: AsyncSession) -> None:
    year = await seed_first_year(session)
    await post(session, year, "2025-04-24", 1)
    await lock_through(session, year, date(2025, 6, 30))
    covered = await redate(session, year, "2025-03-31", None)
    assert codes(covered) == ["company_lock_date"]
    assert covered["blockers"][0]["locked_through"] == "2025-06-30"
    # Only the end changes, and the lock stops long before it.
    assert (await redate(session, year, None, "2026-07-31"))["ok"] is True

  async def test_the_lock_date_may_reach_the_last_kept_day_but_not_the_first_that_changes_hands(self, session: AsyncSession) -> None:
    # Not in the TS: the day after the earlier end is the first one that changes hands.
    year = await seed_first_year(session)
    await lock_through(session, year, date(2026, 7, 31))
    assert (await redate(session, year, None, "2026-07-31", dry_run=True))["ok"] is True
    await run(session, "UPDATE company_settings SET bookkeeping_locked_through = '2026-08-01' WHERE company_id = :c", c=year.company_id)
    assert codes(await redate(session, year, None, "2026-07-31", dry_run=True)) == ["company_lock_date"]

  async def test_refuses_while_an_sie_import_holds_the_year(self, session: AsyncSession) -> None:
    year = await seed_first_year(session)
    await run(
      session,
      """
        WITH imported AS (
          INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status)
          VALUES (:c, :u, 'hold.se', md5(gen_random_uuid()::text), 4, 'completed') RETURNING id)
        UPDATE fiscal_periods SET import_hold = (SELECT id FROM imported) WHERE id = :p
      """,
      c=year.company_id,
      u=year.user_id,
      p=year.fiscal_period_id,
    )
    assert codes(await redate(session, year, "2025-04-23", None)) == ["sie_import_hold"]

  async def test_refuses_when_an_annual_declaration_or_a_tax_decision_for_the_year_exists(self, session: AsyncSession) -> None:
    filed = await seed_first_year(session)
    await file_deadline(session, filed, "inkomstdeklaration_ab")
    declared = await redate(session, filed, "2025-04-23", None)
    assert codes(declared) == ["annual_filing"]
    assert declared["blockers"][0]["message_sv"] == "Följande är redan inlämnat för räkenskapsåret: inkomstdeklaration."

    assessed = await seed_first_year(session)
    await run(
      session,
      """
        INSERT INTO tax_assessment_notices (company_id, user_id, fiscal_period_id, decision_type, decision_date, payment_due_date)
        VALUES (:c, :u, :p, 'final', '2027-08-01', '2027-11-12')
      """,
      c=assessed.company_id,
      u=assessed.user_id,
      p=assessed.fiscal_period_id,
    )
    assert codes(await redate(session, assessed, "2025-04-23", None)) == ["tax_assessment"]

  async def test_keeps_the_bfl_3_kap_shape(self, session: AsyncSession) -> None:
    year = await seed_first_year(session)
    assert codes(await redate(session, year, None, "2026-08-30")) == ["end_not_month_end"]
    too_long = await redate(session, year, "2025-04-23", "2026-10-31")
    assert codes(too_long) == ["exceeds_18_months"]
    assert subset(too_long["blockers"][0], {"months": 19, "max_months": 18})
    assert codes(await redate(session, year, "2026-08-31", "2025-04-23")) == ["end_not_after_start"]

    firm = await seed_first_year(session, entity_type="enskild_firma", end=date(2025, 12, 31))
    assert codes(await redate(session, firm, None, "2026-06-30")) == ["enskild_firma_calendar_year"]
    assert (await redate(session, firm, "2025-04-23", None))["ok"] is True

  async def test_keeps_the_chain_to_the_neighbouring_years(self, session: AsyncSession) -> None:
    year = await seed_first_year(session)
    second = await add_year(session, year, date(2026, 9, 1), date(2027, 8, 31))

    gap = await redate(session, year, None, "2026-06-30")
    assert codes(gap) == ["not_contiguous"]
    assert subset(gap["blockers"][0], {"expected_end": "2026-08-31", "following_period_id": str(second.fiscal_period_id)})

    overlap = await redate(session, year, None, "2026-09-30")
    assert codes(overlap) == ["overlap"]
    assert overlap["blockers"][0]["message_sv"] == "De nya datumen överlappar Räkenskapsår 2026/2027."

    # A later year may not start mid-month, nor away from its predecessor.
    assert sorted(codes(await redate(session, second, "2026-09-02", None))) == ["not_contiguous", "start_not_first_of_month"]


@dataclass(frozen=True, slots=True)
class ClosedYear:
  year: Seeded
  closing_entry_id: UUID


async def seed_closed_first_year(session: AsyncSession, *, lock_date: bool = True) -> ClosedYear:
  """A first year 2025-03-01..2026-02-28, booked from 2025-03-20, closed, locked, behind the lock date."""
  year = await seed_first_year(session, start=date(2025, 3, 1), end=date(2026, 2, 28))
  await post(session, year, "2025-03-20", 1)
  await post(session, year, "2026-02-10", 2)
  closing = await post(session, year, "2026-02-28", 3, "year_end")
  await add_year(session, year, date(2026, 3, 1), date(2027, 2, 28))
  await run(
    session,
    "UPDATE fiscal_periods SET locked_at = now(), is_closed = true, closed_at = now(), closing_entry_id = :e WHERE id = :p",
    e=closing,
    p=year.fiscal_period_id,
  )
  if lock_date:
    await lock_through(session, year, date(2026, 2, 28))
  return ClosedYear(year, closing)


async def close_state(session: AsyncSession, year: Seeded) -> tuple[Any, ...]:
  sql = "SELECT period_start::text, is_closed, locked_at IS NOT NULL, closing_entry_id FROM fiscal_periods WHERE id = :p"
  return tuple((await session.execute(text(sql), {"p": year.fiscal_period_id})).one())


class TestCorrectingTheFirstYearStartAfterTheBokslut:
  """crm#1140: moving the start of the earliest year inside its month reassigns nothing, so the year's close and lock,
  its closing verifikat and the company lock date do not block it; what depends on the exact start still does."""

  async def test_moves_the_start_to_the_registration_day_and_leaves_the_close_the_lock_and_every_verifikat(self, session: AsyncSession) -> None:
    closed = await seed_closed_first_year(session)
    year = closed.year
    before = await entries_snapshot(session, year.company_id)

    result = await redate(session, year, "2025-03-17", None)

    assert subset(
      result,
      {
        "ok": True,
        "changed": True,
        "period": {"period_start": "2025-03-17", "period_end": "2026-02-28"},
        "previous": {"period_start": "2025-03-01", "period_end": "2026-02-28"},
      },
    )
    assert await close_state(session, year) == ("2025-03-17", True, True, closed.closing_entry_id)
    assert await entries_snapshot(session, year.company_id) == before
    assert await audited_starts(session, year) == [("2025-03-01", "2025-03-17")]

    # The locks still hold: nothing can be booked on a day the year gained.
    assert (await redate(session, year, "2025-03-01", None))["ok"] is True
    async with refused(session, "(?i)lock|låst|closed|stängd"):
      await post(session, year, "2025-03-05", 4)

  async def test_a_dry_run_answers_the_same_verdict_on_a_closed_year_and_writes_nothing(self, session: AsyncSession) -> None:
    year = (await seed_closed_first_year(session)).year
    assert subset(await redate(session, year, "2025-03-17", None, dry_run=True), {"ok": True, "changed": True, "dry_run": True})
    assert (await dates(session, year))[0] == "2025-03-01"

  async def test_still_refuses_a_start_in_another_month_an_end_move_and_a_rename_on_the_closed_year(self, session: AsyncSession) -> None:
    year = (await seed_closed_first_year(session)).year
    other_month = codes(await redate(session, year, "2025-04-01", None))
    assert {"period_closed", "period_locked", "year_end_entries", "company_lock_date"} <= set(other_month)
    assert {"period_closed", "period_locked"} <= set(codes(await redate(session, year, "2025-03-17", "2026-01-31")))
    assert {"period_closed", "period_locked"} <= set(codes(await redate(session, year, "2025-03-17", None, name="Första räkenskapsåret")))
    assert (await dates(session, year))[0] == "2025-03-01"

  async def test_still_refuses_when_a_verifikat_would_fall_outside_naming_it(self, session: AsyncSession) -> None:
    year = (await seed_closed_first_year(session)).year
    result = await redate(session, year, "2025-03-21", None)
    assert codes(result) == ["entries_outside"]
    assert subset(result["blockers"][0], {"count": 1, "first_date": "2025-03-20"})

  async def test_still_refuses_when_opening_balances_an_annual_report_or_a_filed_declaration_depend_on_the_start(self, session: AsyncSession) -> None:
    with_ib = await seed_first_year(session, start=date(2025, 3, 1), end=date(2026, 2, 28))
    await post(session, with_ib, "2025-03-01", 1, "opening_balance")
    await run(session, "UPDATE fiscal_periods SET locked_at = now() WHERE id = :p", p=with_ib.fiscal_period_id)
    assert {"opening_balance", "entries_outside"} <= set(codes(await redate(session, with_ib, "2025-03-17", None)))

    with_report = (await seed_closed_first_year(session)).year
    await run(
      session,
      """
        INSERT INTO annual_report_versions
          (company_id, fiscal_period_id, user_id, version_number, schema_version, framework, report_data, content_hash, status, finalized_at)
        VALUES (:c, :p, :u, 1, '1', 'k2', '{}', repeat('e', 64), 'ready_for_signature', now())
      """,
      c=with_report.company_id,
      p=with_report.fiscal_period_id,
      u=with_report.user_id,
    )
    assert codes(await redate(session, with_report, "2025-03-17", None)) == ["annual_report"]

    declared = (await seed_closed_first_year(session)).year
    await file_deadline(session, declared, "moms_yearly")
    assert codes(await redate(session, declared, "2025-03-17", None)) == ["annual_filing"]

  async def test_only_the_earliest_year_a_closed_later_year_keeps_every_refusal(self, session: AsyncSession) -> None:
    first = await seed_first_year(session, start=date(2024, 3, 15), end=date(2025, 2, 28))
    later = await add_year(session, first, date(2025, 3, 1), date(2026, 2, 28))
    await run(session, "UPDATE fiscal_periods SET locked_at = now(), is_closed = true, closed_at = now() WHERE id = :p", p=later.fiscal_period_id)
    blocked = set(codes(await redate(session, later, "2025-03-17", None)))
    assert {"period_closed", "period_locked", "start_not_first_of_month", "not_contiguous"} <= blocked

  async def test_a_writing_member_corrects_it_through_a_session(self, session: AsyncSession) -> None:
    year = (await seed_closed_first_year(session, lock_date=False)).year
    result = await redate(session, year, "2025-03-17", "2026-02-28")
    assert subset(result, {"ok": True, "changed": True, "period": {"period_start": "2025-03-17"}})


class TestActorGate:
  async def test_refuses_without_an_actor_for_a_viewer_and_for_an_outsider(self, session: AsyncSession) -> None:
    year = await seed_first_year(session)
    viewer = await insert_user(session)
    await insert_company_member(session, year.company_id, viewer, "viewer")
    outsider = await insert_user(session)
    for actor in (None, viewer, outsider):
      assert await redate(session, year, "2025-04-23", None, actor=actor) == {"ok": False, "code": "FORBIDDEN"}
    assert (await dates(session, year))[0] == "2025-04-24"

  async def test_a_session_acts_as_itself(self, session: AsyncSession) -> None:
    year = await seed_first_year(session)
    outsider = await insert_user(session)
    assert await redate(session, year, "2025-04-23", "2026-08-31", actor=outsider) == {"ok": False, "code": "FORBIDDEN"}

  async def test_a_writing_member_re_dates_through_a_session(self, session: AsyncSession) -> None:
    year = await seed_first_year(session)
    member = await insert_user(session)
    await insert_company_member(session, year.company_id, member, "member")
    result = await redate(session, year, "2025-04-23", "2026-08-31", actor=member)
    assert subset(result, {"ok": True, "changed": True, "period": {"period_start": "2025-04-23"}})

  async def test_answers_period_not_found_for_a_year_of_another_company(self, session: AsyncSession) -> None:
    year = await seed_first_year(session)
    other = await seed_first_year(session)
    mixed = Seeded(year.user_id, year.company_id, other.fiscal_period_id)
    assert await redate(session, mixed, "2025-04-23", None) == {"ok": False, "code": "PERIOD_NOT_FOUND"}


class TestAFiledInk3:
  @pytest.mark.parametrize("status", ["submitted", "confirmed"])
  async def test_refuses_to_move_a_year_whose_ink3_is_filed(self, session: AsyncSession, status: str) -> None:
    year = await seed_first_year(session, entity_type="ideell_forening")
    await file_deadline(session, year, "inkomstdeklaration_ideell_forening", status)
    result = await redate(session, year, "2025-04-23", None)
    assert subset(result, {"ok": False, "code": "FISCAL_PERIOD_DATES_BLOCKED"})
    assert codes(result) == ["annual_filing"]
    assert result["blockers"][0]["message_sv"] == "Följande är redan inlämnat för räkenskapsåret: inkomstdeklaration."
    assert (await dates(session, year))[0] == "2025-04-24"

  async def test_lets_the_year_move_while_its_ink3_is_not_filed_yet(self, session: AsyncSession) -> None:
    year = await seed_first_year(session, entity_type="ideell_forening")
    await file_deadline(session, year, "inkomstdeklaration_ideell_forening", "upcoming")
    result = await redate(session, year, "2025-04-23", None, dry_run=True)
    assert codes(result) == []
    assert result["ok"] is True
