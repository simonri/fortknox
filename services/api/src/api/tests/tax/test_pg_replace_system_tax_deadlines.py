"""Port of tests/pg/replace-system-tax-deadlines.pg.test.ts (migration 20261113020219): a company's pending system tax
deadlines are replaced in one transaction under a per-company lock, so two regenerations that overlap (the nightly repair
racing a settings save) leave one whole set.

replace_system_tax_deadlines is api.tax.deadline_generator's. Its refusal of rows that are not the company's system rows is
a ValueError where the SQL raised 22023. It ran with its caller's rights: 'under the caller rights' is the port's own check
(a user who may not write the company is refused, the user-less nightly pass is not). The two lock cases run on two sessions
of a scratch database that really commit. test_deadline_generator_db.py holds the function's other callers.
"""

import asyncio
import json
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
from api.tax.deadline_generator import replace_system_tax_deadlines
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_user, refused, scalar, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

pytestmark = pytest.mark.asyncio

FROM = "2026-11-12"
TO = "2028-12-31"


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "replace_deadlines") as url:
    yield url


def generator_row(company_id: UUID, type_: str, period: str, due_date: str, **overrides: Any) -> dict[str, Any]:
  """A row as generate_tax_deadlines_for_user builds it."""
  return {
    "company_id": str(company_id),
    "title": f"{type_} {period}",
    "due_date": due_date,
    "due_time": None,
    "deadline_type": "tax",
    "priority": "important",
    "is_completed": False,
    "completed_at": None,
    "source": "system",
    "status": "upcoming",
    "status_changed_at": "2026-11-12T08:00:00.000Z",
    "notes": None,
    "customer_id": None,
    "tax_deadline_type": type_,
    "tax_period": period,
    "linked_report_type": "vat",
    "linked_report_period": {"year": int(period[:4]), "month": int(period[5:7])} if period[:4].isdigit() and period[5:7].isdigit() else None,
    "reminder_offsets": [14, 7, 1, 0],
    "is_auto_generated": True,
    "tax_assessment_notice_id": None,
    **overrides,
  }


async def replace(session: AsyncSession, company_id: UUID, rows: list[dict[str, Any]]) -> dict[str, int]:
  return await replace_system_tax_deadlines(session, company_id, rows, from_date=FROM, to_date=TO)


async def insert_existing(
  session: AsyncSession,
  company_id: UUID,
  period: str,
  due_date: str,
  *,
  source: str = "system",
  is_completed: bool = False,
  dismissed: bool = False,
  type_: str = "moms_monthly",
  notice_id: UUID | None = None,
) -> UUID:
  """A deadline that is already in the table before the replacement."""
  return await scalar(
    session,
    """
    INSERT INTO deadlines (company_id, title, due_date, deadline_type, source, is_auto_generated, is_completed, dismissed_at,
                           tax_deadline_type, tax_period, tax_assessment_notice_id)
    VALUES (:c, 'Befintlig', :due, 'tax', :source, true, :completed, :dismissed, :type, :period, :notice) RETURNING id
    """,
    c=company_id,
    due=date.fromisoformat(due_date),
    source=source,
    completed=is_completed,
    dismissed=datetime.now(UTC) if dismissed else None,
    type=type_,
    period=period,
    notice=notice_id,
  )


async def insert_notice(session: AsyncSession, company: Seeded, payment_due_date: str, decision_type: str = "final") -> UUID:
  """A slutskattebesked (or an omprövningsbeslut) whose kvarskatt falls due on `payment_due_date`."""
  return await scalar(
    session,
    """
    INSERT INTO tax_assessment_notices (company_id, user_id, fiscal_period_id, decision_type, decision_date, payment_due_date)
    VALUES (:c, :u, :p, :type, '2026-07-01', :due) RETURNING id
    """,
    c=company.company_id,
    u=company.user_id,
    p=company.fiscal_period_id,
    type=decision_type,
    due=date.fromisoformat(payment_due_date),
  )


async def insert_kvarskatt(session: AsyncSession, company_id: UUID, notice_id: UUID, due_date: str, **values: Any) -> UUID:
  return await insert_existing(session, company_id, f"notice:{notice_id}", due_date, type_="kvarskatt", notice_id=notice_id, **values)


def notice_row(company_id: UUID, notice_id: UUID, due_date: str) -> dict[str, Any]:
  """The kvarskatt row the generator builds for a notice (deadline_config, type 'kvarskatt')."""
  return generator_row(
    company_id,
    "kvarskatt",
    f"notice:{notice_id}",
    due_date,
    priority="critical",
    linked_report_type=None,
    linked_report_period=None,
    tax_assessment_notice_id=str(notice_id),
  )


async def deadline_keys(session: AsyncSession, company_id: UUID, where: str = "") -> list[str]:
  """The company's rows as type:period:due date, sorted: what the deadlines page shows."""
  rows = await session.execute(
    text(f"SELECT tax_deadline_type || ':' || tax_period || ':' || due_date::text AS key FROM deadlines WHERE company_id = :c {where}"), {"c": company_id}
  )
  return sorted(rows.scalars())


async def exists(session: AsyncSession, deadline_id: UUID) -> bool:
  return await scalar(session, "SELECT EXISTS (SELECT 1 FROM deadlines WHERE id = :id)", id=deadline_id)


async def wait_until_blocked_on_lock(engine: AsyncEngine, pid: int) -> None:
  """Poll until the backend is parked on a heavyweight lock (an advisory lock is one)."""
  async with AsyncSession(engine) as probe:
    for _ in range(150):
      wait = await scalar(probe, "SELECT wait_event_type FROM pg_stat_activity WHERE pid = :p", p=pid)
      await probe.rollback()
      if wait == "Lock":
        return
      await asyncio.sleep(0.02)
  raise AssertionError(f"Backend {pid} never blocked on a lock after 3000ms")


class TestTheNewSetInTheOldPendingSetOut:
  async def test_inserts_the_generator_rows_with_what_they_carry_and_deletes_the_other_pending_system_rows_in_the_window(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    old_pending = await insert_existing(session, company_id, "2026-10", "2026-12-12")
    old_other_type = await insert_existing(session, company_id, "2026-11", "2026-12-14", type_="f_skatt")

    outcome = await replace(
      session,
      company_id,
      [
        generator_row(company_id, "moms_monthly", "2026-10", "2026-12-14", notes="Ring revisorn", status="in_progress"),
        generator_row(company_id, "moms_monthly", "2026-11", "2027-01-12"),
      ],
    )

    assert outcome == {"created": 2, "deleted": 2}
    assert not await exists(session, old_pending)
    assert not await exists(session, old_other_type)
    assert await deadline_keys(session, company_id) == ["moms_monthly:2026-10:2026-12-14", "moms_monthly:2026-11:2027-01-12"]
    stored = await scalar(
      session,
      """
      SELECT jsonb_build_object('title', title, 'source', source, 'status', status, 'notes', notes, 'priority', priority,
                                'is_auto_generated', is_auto_generated, 'is_completed', is_completed, 'reminder_offsets', reminder_offsets,
                                'linked_report_type', linked_report_type, 'linked_report_period', linked_report_period, 'user_id', user_id)::text
        FROM deadlines WHERE company_id = :c AND tax_period = '2026-10'
      """,
      c=company_id,
    )
    assert json.loads(stored) == {
      "title": "moms_monthly 2026-10",
      "source": "system",
      "status": "in_progress",
      "notes": "Ring revisorn",
      "priority": "important",
      "is_auto_generated": True,
      "is_completed": False,
      "reminder_offsets": [14, 7, 1, 0],
      "linked_report_type": "vat",
      "linked_report_period": {"year": 2026, "month": 10},
      "user_id": None,
    }

  async def test_keeps_completed_dismissed_and_user_rows_rows_outside_the_window_and_other_companies(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    other_id = (await seed_company(session)).company_id
    kept = [
      await insert_existing(session, company_id, "2026-08", "2026-12-01", is_completed=True),
      await insert_existing(session, company_id, "2026-09", "2026-12-02", dismissed=True),
      await insert_existing(session, company_id, "2026-07", "2026-12-03", source="user"),
      # A past-due pending row is before the window: never deleted.
      await insert_existing(session, company_id, "2026-06", "2026-11-11"),
      await insert_existing(session, company_id, "2029-01", "2029-01-01"),
      await insert_existing(session, other_id, "2026-10", "2026-12-12"),
    ]
    replaced = await insert_existing(session, company_id, "2026-10", "2026-12-12")

    assert await replace(session, company_id, [generator_row(company_id, "moms_monthly", "2026-10", "2026-12-14")]) == {"created": 1, "deleted": 1}
    assert not await exists(session, replaced)
    assert [await exists(session, id_) for id_ in kept] == [True] * 6

  async def test_an_empty_set_removes_the_pending_rows_the_obligation_no_longer_applies(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    await insert_existing(session, company_id, "2026-10", "2026-12-12")
    filed = await insert_existing(session, company_id, "2026-09", "2026-12-01", is_completed=True)

    assert await replace(session, company_id, []) == {"created": 0, "deleted": 1}
    assert await exists(session, filed)
    assert await deadline_keys(session, company_id, "AND is_completed = false") == []

  async def test_a_failed_insert_leaves_the_old_set_exactly_as_it_was(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    old = await insert_existing(session, company_id, "2026-10", "2026-12-12")

    async with refused(session) as refusal:
      await replace(
        session,
        company_id,
        [
          generator_row(company_id, "moms_monthly", "2026-10", "2026-12-14"),
          # Breaks the priority CHECK: the whole replacement is refused.
          generator_row(company_id, "moms_monthly", "2026-11", "2027-01-12", priority="urgent"),
        ],
      )
    assert refusal.sqlstate == "23514"
    assert await exists(session, old)
    assert await deadline_keys(session, company_id) == ["moms_monthly:2026-10:2026-12-12"]


class TestANoticeAlreadyPastItsDueDate:
  """crm#2084. The generator writes a notice's row even when its date has passed, so a newly entered overdue kvarskatt is
  still shown. Its old pending row sits before the window, which the window delete never reached: every regeneration
  added one more pending kvarskatt for the same notice."""

  async def test_every_regeneration_leaves_the_notice_one_pending_row_the_new_one(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    company_id = company.company_id
    notice = await insert_notice(session, company, "2026-11-02")
    old = await insert_kvarskatt(session, company_id, notice, "2026-11-02")
    # An unfiled moms period before the window: an overdue obligation the new set does not restate, so it stays.
    overdue_moms = await insert_existing(session, company_id, "2026-08", "2026-10-12")

    for _ in range(3):
      assert await replace(session, company_id, [notice_row(company_id, notice, "2026-11-02")]) == {"created": 1, "deleted": 1}

    assert not await exists(session, old)
    assert await exists(session, overdue_moms)
    assert await deadline_keys(session, company_id, "AND tax_deadline_type = 'kvarskatt'") == [f"kvarskatt:notice:{notice}:2026-11-02"]

  async def test_a_notice_moved_to_another_past_date_keeps_one_row_on_the_new_date(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    company_id = company.company_id
    notice = await insert_notice(session, company, "2026-11-05")
    await insert_kvarskatt(session, company_id, notice, "2026-11-02")

    assert await replace(session, company_id, [notice_row(company_id, notice, "2026-11-05")]) == {"created": 1, "deleted": 1}
    assert await deadline_keys(session, company_id) == [f"kvarskatt:notice:{notice}:2026-11-05"]

  async def test_keeps_the_notices_completed_and_dismissed_rows_another_notice_the_set_leaves_out_and_the_notices_of_other_companies(
    self, session: AsyncSession
  ) -> None:
    company, other = await seed_company(session), await seed_company(session)
    company_id = company.company_id
    notice = await insert_notice(session, company, "2026-11-02")
    unlisted = await insert_notice(session, company, "2026-10-02", "reassessment")
    others = await insert_notice(session, other, "2026-11-02")
    kept = [
      await insert_kvarskatt(session, company_id, notice, "2026-11-02", is_completed=True),
      await insert_kvarskatt(session, company_id, notice, "2026-11-02", dismissed=True),
      # Same company, overdue and pending, but its notice is not in the set.
      await insert_kvarskatt(session, company_id, unlisted, "2026-10-02"),
      await insert_kvarskatt(session, other.company_id, others, "2026-11-02"),
    ]

    assert await replace(session, company_id, [notice_row(company_id, notice, "2026-11-02")]) == {"created": 1, "deleted": 0}
    assert [await exists(session, id_) for id_ in kept] == [True] * 4

  async def test_before_the_window_only_a_notices_row_is_replaced_an_overdue_row_of_a_period_the_new_set_dates_later_stays(self, session: AsyncSession) -> None:
    # A helårsmoms period can hold an overdue row on its EU-trade date next to a row on the later date. The overdue one
    # may be a missed filing, and a replacement never hides one.
    company_id = (await seed_company(session)).company_id
    overdue = await insert_existing(session, company_id, "2025", "2026-02-26", type_="moms_yearly")
    await replace(session, company_id, [generator_row(company_id, "moms_yearly", "2025", "2026-12-01")])
    assert await exists(session, overdue)


class TestWhatItRefuses:
  async def test_a_row_of_another_company_or_one_that_is_not_a_system_row(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    other_id = (await seed_company(session)).company_id
    old = await insert_existing(session, company_id, "2026-10", "2026-12-12")

    for row in (
      generator_row(other_id, "moms_monthly", "2026-10", "2026-12-14"),
      generator_row(company_id, "moms_monthly", "2026-10", "2026-12-14", source="user"),
    ):
      with pytest.raises(ValueError, match="must be a system deadline of company"):
        await replace(session, company_id, [row])

    assert await exists(session, old)
    assert await deadline_keys(session, other_id) == []

  async def test_a_column_the_table_does_not_have_loudly_with_the_old_set_intact(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    old = await insert_existing(session, company_id, "2026-10", "2026-12-12")
    async with refused(session) as refusal:
      await replace(session, company_id, [generator_row(company_id, "moms_monthly", "2026-10", "2026-12-14", no_such_column=1)])
    assert refusal.sqlstate == "42703"
    assert await exists(session, old)


class TestTwoRegenerationsOfOneCompany:
  async def test_the_second_waits_for_the_first_and_replaces_its_set_whole(self, scratch_url: str) -> None:
    engine = create_async_engine(scratch_url)
    try:
      async with AsyncSession(engine) as seeding, seeding.begin():
        company_id = (await seed_company(seeding)).company_id
        await insert_existing(seeding, company_id, "2026-10", "2026-12-12")
      # The nightly repair, computed from the settings it read...
      repair_set = [generator_row(company_id, "moms_monthly", "2026-10", "2026-12-14"), generator_row(company_id, "moms_monthly", "2026-11", "2027-01-12")]
      # ...and a settings save that moved the company to quarterly moms.
      save_set = [
        generator_row(company_id, "moms_quarterly", "2026-Q4", "2027-02-12"),
        generator_row(company_id, "f_skatt", "2026-12", "2026-12-14"),
      ]
      async with AsyncSession(engine) as first, AsyncSession(engine) as second:
        await replace(first, company_id, repair_set)
        pid = await scalar(second, "SELECT pg_backend_pid()")
        pending = asyncio.create_task(replace(second, company_id, save_set))
        try:
          await wait_until_blocked_on_lock(engine, pid)
          await first.commit()
          # It saw the first set once it could run, and removed all of it.
          assert await asyncio.wait_for(pending, timeout=10) == {"created": 2, "deleted": 2}
          await second.commit()
        finally:
          await first.rollback()
          if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        assert await deadline_keys(first, company_id) == ["f_skatt:2026-12:2026-12-14", "moms_quarterly:2026-Q4:2027-02-12"]
    finally:
      await engine.dispose()

  async def test_another_company_is_not_held_up(self, scratch_url: str) -> None:
    engine = create_async_engine(scratch_url)
    try:
      async with AsyncSession(engine) as seeding, seeding.begin():
        one, two = (await seed_company(seeding)).company_id, (await seed_company(seeding)).company_id
      async with AsyncSession(engine) as first, AsyncSession(engine) as second:
        await replace(first, one, [generator_row(one, "moms_monthly", "2026-10", "2026-12-14")])
        # Resolves while the first transaction is still open.
        outcome = await asyncio.wait_for(replace(second, two, [generator_row(two, "moms_monthly", "2026-10", "2026-12-14")]), timeout=10)
        assert outcome == {"created": 1, "deleted": 0}
        await second.commit()
        await first.commit()
        for company_id in (one, two):
          assert await deadline_keys(first, company_id) == ["moms_monthly:2026-10:2026-12-14"]
    finally:
      await engine.dispose()


class TestUnderTheCallersRights:
  async def test_a_member_of_the_company_replaces_its_set(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_existing(session, s.company_id, "2026-10", "2026-12-12")
    async with as_user(session, s.user_id, s.company_id):
      outcome = await replace(session, s.company_id, [generator_row(s.company_id, "moms_monthly", "2026-10", "2026-12-14")])
    assert outcome == {"created": 1, "deleted": 1}
    assert await deadline_keys(session, s.company_id) == ["moms_monthly:2026-10:2026-12-14"]

  async def test_the_nightly_repair_which_has_no_user_replaces_the_set(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    old = await insert_existing(session, company_id, "2026-10", "2026-12-12")
    outcome = await replace(
      session,
      company_id,
      [generator_row(company_id, "moms_monthly", "2026-10", "2026-12-14"), generator_row(company_id, "moms_monthly", "2026-11", "2027-01-12")],
    )
    assert outcome == {"created": 2, "deleted": 1}
    assert not await exists(session, old)
    assert await deadline_keys(session, company_id) == ["moms_monthly:2026-10:2026-12-14", "moms_monthly:2026-11:2027-01-12"]

  async def test_someone_outside_the_company_writes_nothing(self, session: AsyncSession) -> None:
    """Added in the port: neither does a viewer, whom the deadlines policies kept to reading."""
    company_id = (await seed_company(session)).company_id
    old = await insert_existing(session, company_id, "2026-10", "2026-12-12")
    stranger, viewer = await insert_user(session), await insert_user(session)
    await insert_company_member(session, company_id, viewer, "viewer")

    for user_id in (stranger, viewer):
      async with as_user(session, user_id, company_id):
        with pytest.raises(PermissionError, match="row-level security"):
          await replace(session, company_id, [generator_row(company_id, "moms_monthly", "2026-10", "2026-12-14")])

    assert await exists(session, old)
    assert await deadline_keys(session, company_id) == ["moms_monthly:2026-10:2026-12-12"]
