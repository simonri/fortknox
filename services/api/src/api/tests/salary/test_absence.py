"""Port of src/lib/salary/__tests__/absence.test.ts (29 cases): api.salary.absence range expansion (weekend skipping,
the 92-day cap), the natural-key upsert, the 24h-trigger mapping, range deletes with counts, and the register lock (a
run in review/approved/paid/booked that already read the dates refuses the write, dry runs included).

The TS queued the employee lookup, the register-lock read and the upsert answer. Here they are rows: the employee, a
March run in review, and the database's own refusals (the real 24h cap and hours CHECK; a trigger raising 42501 or
57014 for the privilege denial and the timeout). `fromCalls()` assertions become "nothing was written" counts.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.salary.absence import ABSENCE_RANGE_MAX_DAYS, delete_absence_range, expand_date_range, list_absence_days, upsert_absence_day, upsert_absence_range
from api.tests.salary.conftest import count, insert_employee, insert_run, insert_run_employee, refuse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

UNKNOWN = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


async def review_run_march(session: AsyncSession, company: UUID, user: User) -> UUID:
  """March 2026, calculated (in review), legacy NULL window: it locks 2026-03-01..31."""
  return await insert_run(session, company, user.id, period_month=3, payment_date="2026-03-25", status="review")


async def absence_rows(session: AsyncSession, employee_id: UUID) -> int:
  return await count(session, "SELECT count(*) FROM salary_absence_days WHERE employee_id = :e", e=employee_id)


async def absence_day(
  session: AsyncSession, company: UUID, employee_id: UUID, day: str, absence_type: str = "sick", carried_to_run_id: UUID | None = None
) -> None:
  await session.execute(
    text("INSERT INTO salary_absence_days (company_id, employee_id, absence_date, absence_type, hours, carried_to_run_id) VALUES (:c, :e, :d, :t, 8, :r)"),
    {"c": company, "e": employee_id, "d": date.fromisoformat(day), "t": absence_type, "r": carried_to_run_id},
  )


class TestExpandDateRange:
  def test_expands_an_inclusive_range_and_skips_weekends_by_default(self) -> None:
    assert expand_date_range("2026-03-02", "2026-03-08") == ["2026-03-02", "2026-03-03", "2026-03-04", "2026-03-05", "2026-03-06"]

  def test_includes_weekends_when_asked(self) -> None:
    assert expand_date_range("2026-03-06", "2026-03-08", include_weekends=True) == ["2026-03-06", "2026-03-07", "2026-03-08"]

  def test_handles_a_single_day(self) -> None:
    assert expand_date_range("2026-03-03", "2026-03-03") == ["2026-03-03"]

  def test_returns_none_for_inverted_ranges(self) -> None:
    assert expand_date_range("2026-03-08", "2026-03-02") is None

  def test_returns_none_when_the_span_exceeds_the_cap(self) -> None:
    assert expand_date_range("2026-01-01", "2026-06-30") is None
    assert expand_date_range("2026-01-01", "2026-04-02") is not None
    assert ABSENCE_RANGE_MAX_DAYS == 92

  def test_crosses_dst_transitions_without_dropping_or_duplicating_days(self) -> None:
    days = expand_date_range("2026-03-27", "2026-03-31", include_weekends=True)
    assert days == ["2026-03-27", "2026-03-28", "2026-03-29", "2026-03-30", "2026-03-31"]


@pytest.mark.asyncio
class TestUpsertAbsenceRange:
  async def test_returns_employee_not_found_for_an_unknown_employee(self, session: AsyncSession, company: UUID) -> None:
    result = await upsert_absence_range(session, company_id=company, employee_id=UNKNOWN, from_="2026-03-02", to="2026-03-06", absence_type="sick")
    assert result == {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}

  async def test_returns_absence_range_too_large_beyond_the_cap(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    result = await upsert_absence_range(session, company_id=company, employee_id=str(eid), from_="2026-01-01", to="2026-12-31", absence_type="sick")
    assert (result["ok"], result["code"]) == (False, "ABSENCE_RANGE_TOO_LARGE")

  async def test_bulk_upserts_the_expanded_weekday_rows(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    result = await upsert_absence_range(session, company_id=company, employee_id=str(eid), from_="2026-03-02", to="2026-03-03", absence_type="sick")
    assert result["ok"] is True
    assert result["data"]["count"] == 2
    assert await absence_rows(session, eid) == 2

  async def test_dry_run_expands_without_touching_the_register(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    result = await upsert_absence_range(
      session, company_id=company, employee_id=str(eid), from_="2026-03-02", to="2026-03-06", absence_type="vab", hours_per_day=4, dry_run=True
    )
    assert result["ok"] is True
    assert result["data"]["count"] == 5
    assert result["data"]["days"][0] == {"absence_date": "2026-03-02", "absence_type": "vab", "hours": 4, "carried_to_run_id": None}
    assert await absence_rows(session, eid) == 0

  async def test_refuses_dates_a_run_in_review_has_already_read(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    run_id = await review_run_march(session, company, user)
    result = await upsert_absence_range(session, company_id=company, employee_id=str(eid), from_="2026-03-02", to="2026-03-03", absence_type="sick")
    assert result["ok"] is False
    assert result["code"] == "SALARY_REGISTER_DATES_LOCKED_BY_RUN"
    assert result["details"] == {
      "salary_run_id": str(run_id),
      "status": "review",
      "period_year": 2026,
      "period_month": 3,
      "deviation_period_start": "2026-03-01",
      "deviation_period_end": "2026-03-31",
      "locked_dates": ["2026-03-02", "2026-03-03"],
      "settled": False,
      "reason": "run_not_settled",
    }
    assert await absence_rows(session, eid) == 0

  async def test_reports_the_lock_on_a_dry_run_too(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await review_run_march(session, company, user)
    result = await upsert_absence_range(
      session, company_id=company, employee_id=str(eid), from_="2026-03-02", to="2026-03-03", absence_type="sick", dry_run=True
    )
    assert (result["ok"], result["code"]) == (False, "SALARY_REGISTER_DATES_LOCKED_BY_RUN")

  async def test_does_not_lock_dates_outside_every_locking_window(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await review_run_march(session, company, user)
    result = await upsert_absence_range(session, company_id=company, employee_id=str(eid), from_="2026-04-01", to="2026-04-01", absence_type="sick")
    assert result["ok"] is True
    assert await absence_rows(session, eid) == 1

  async def test_maps_the_24h_cap_trigger_to_absence_hours_conflict(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await session.execute(
      text("INSERT INTO salary_worked_days (company_id, employee_id, work_date, hours) VALUES (:c, :e, '2026-03-02', 8)"), {"c": company, "e": eid}
    )
    result = await upsert_absence_range(
      session, company_id=company, employee_id=str(eid), from_="2026-03-02", to="2026-03-02", absence_type="sick", hours_per_day=20
    )
    assert (result["ok"], result["code"]) == (False, "ABSENCE_HOURS_CONFLICT")

  async def test_maps_a_non_24h_check_violation_to_validation_error(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    # 30 h would meet the 24h cap trigger first (it runs before the CHECK): a non-positive day reaches the CHECK.
    result = await upsert_absence_range(
      session, company_id=company, employee_id=str(eid), from_="2026-03-02", to="2026-03-02", absence_type="sick", hours_per_day=-1
    )
    assert (result["ok"], result["code"]) == (False, "VALIDATION_ERROR")
    assert "salary_absence_days_hours_check" in result["details"]["message"]

  async def test_maps_a_privilege_denial_to_db_permission_denied_with_the_message(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await refuse(
      session,
      "salary_absence_days",
      "BEFORE INSERT",
      message='new row violates row-level security policy for table "salary_absence_franvaro_audit"',
      errcode="42501",
    )
    result = await upsert_absence_range(session, company_id=company, employee_id=str(eid), from_="2026-03-02", to="2026-03-02", absence_type="parental")
    assert (result["ok"], result["code"]) == (False, "DB_PERMISSION_DENIED")
    assert "row-level security" in result["details"]["message"]

  async def test_keeps_unrecognized_db_errors_as_internal_error(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await refuse(session, "salary_absence_days", "BEFORE INSERT", message="canceling statement due to statement timeout", errcode="57014")
    result = await upsert_absence_range(session, company_id=company, employee_id=str(eid), from_="2026-03-02", to="2026-03-02", absence_type="sick")
    assert (result["ok"], result["code"]) == (False, "INTERNAL_ERROR")


@pytest.mark.asyncio
class TestUpsertAbsenceDay:
  async def test_replaces_the_date_type_row_via_an_atomic_upsert(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await absence_day(session, company, eid, "2026-03-02")
    result = await upsert_absence_day(session, company_id=company, employee_id=str(eid), day={"absence_date": "2026-03-02", "absence_type": "sick", "hours": 4})
    assert result["ok"] is True
    assert result["data"]["absence_date"] == "2026-03-02"
    assert result["data"]["hours"] == 4
    assert await absence_rows(session, eid) == 1

  async def test_refuses_a_single_day_a_calculated_run_has_already_read(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    run_id = await review_run_march(session, company, user)
    result = await upsert_absence_day(session, company_id=company, employee_id=str(eid), day={"absence_date": "2026-03-02", "absence_type": "sick", "hours": 8})
    assert (result["ok"], result["code"]) == (False, "SALARY_REGISTER_DATES_LOCKED_BY_RUN")
    assert (result["details"]["salary_run_id"], result["details"]["locked_dates"]) == (str(run_id), ["2026-03-02"])
    assert await absence_rows(session, eid) == 0


@pytest.mark.asyncio
class TestListAndDeleteAbsenceRange:
  async def test_lists_rows_within_the_range(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await absence_day(session, company, eid, "2026-03-02")
    await absence_day(session, company, eid, "2026-04-02")
    result = await list_absence_days(session, company_id=company, employee_id=str(eid), from_="2026-03-01", to="2026-03-31")
    assert result["ok"] is True
    assert [r["absence_date"] for r in result["data"]] == ["2026-03-02"]

  async def test_deletes_a_range_and_reports_the_count(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    for day in ("2026-03-02", "2026-03-03", "2026-03-04"):
      await absence_day(session, company, eid, day)
    await absence_day(session, company, eid, "2026-03-05", "vab")
    result = await delete_absence_range(session, company_id=company, employee_id=str(eid), from_="2026-03-01", to="2026-03-31", absence_type="sick")
    assert result == {"ok": True, "data": {"deleted_count": 3}}
    assert await absence_rows(session, eid) == 1

  async def test_dry_run_delete_counts_without_deleting(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await absence_day(session, company, eid, "2026-03-02")
    await absence_day(session, company, eid, "2026-03-03", "vab")
    result = await delete_absence_range(session, company_id=company, employee_id=str(eid), from_="2026-03-01", to="2026-03-31", dry_run=True)
    assert result == {"ok": True, "data": {"deleted_count": 2}}
    assert await absence_rows(session, eid) == 2

  async def test_refuses_a_range_delete_when_a_row_in_it_was_read_by_a_calculated_run(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    for day in ("2026-03-30", "2026-03-31", "2026-04-01"):
      await absence_day(session, company, eid, day)
    run_id = await review_run_march(session, company, user)
    result: dict[str, Any] = await delete_absence_range(
      session, company_id=company, employee_id=str(eid), from_="2026-03-30", to="2026-04-02", absence_type="sick"
    )
    assert (result["ok"], result["code"]) == (False, "SALARY_REGISTER_DATES_LOCKED_BY_RUN")
    assert (result["details"]["salary_run_id"], result["details"]["locked_dates"]) == (str(run_id), ["2026-03-30", "2026-03-31"])
    assert await absence_rows(session, eid) == 3

  async def test_a_range_over_a_locked_window_with_nothing_registered_there_is_not_refused(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await review_run_march(session, company, user)
    result = await delete_absence_range(session, company_id=company, employee_id=str(eid), from_="2026-03-30", to="2026-04-02")
    assert result == {"ok": True, "data": {"deleted_count": 0}}

  async def test_deletes_a_late_day_carried_to_a_draft_run(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid, _, november = await october_paid_november_draft(session, company, user)
    await absence_day(session, company, eid, "2026-10-19", absence_type="parental", carried_to_run_id=november)
    result = await delete_absence_range(session, company_id=company, employee_id=str(eid), from_="2026-10-19", to="2026-10-19", absence_type="parental")
    assert result == {"ok": True, "data": {"deleted_count": 1}}


async def october_paid_november_draft(session: AsyncSession, company: UUID, user: User) -> tuple[UUID, UUID, UUID]:
  """An employee paid monthly on October's booked run and on November's draft."""
  eid = await insert_employee(session, company, user.id, monthly_salary=30000)
  october = await insert_run(session, company, user.id, period_month=10, status="booked")
  november = await insert_run(session, company, user.id, period_month=11)
  for run in (october, november):
    await insert_run_employee(session, company, run, eid)
  return eid, october, november


@pytest.mark.asyncio
class TestLateDays:
  """Absence known after its run was paid."""

  async def test_refuses_a_new_day_a_booked_run_read_and_names_the_run_it_goes_to(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid, october, november = await october_paid_november_draft(session, company, user)
    result = await upsert_absence_range(session, company_id=company, employee_id=str(eid), from_="2026-10-19", to="2026-10-23", absence_type="parental")
    assert (result["ok"], result["code"]) == (False, "SALARY_REGISTER_DATES_LOCKED_BY_RUN")
    details = result["details"]
    assert (details["salary_run_id"], details["settled"], details["reason"]) == (str(october), True, "late_day_needs_later_run")
    assert details["locked_dates"] == ["2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23"]
    assert details["later_salary_run"] == {"salary_run_id": str(november), "status": "draft", "period_year": 2026, "period_month": 11}
    assert await absence_rows(session, eid) == 0

  async def test_registers_the_days_on_their_real_dates_carried_to_the_next_draft_run(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid, october, november = await october_paid_november_draft(session, company, user)
    await session.execute(text("UPDATE salary_run_employees SET calculation_breakdown = '{}'"))
    result = await upsert_absence_range(
      session,
      company_id=company,
      employee_id=str(eid),
      from_="2026-10-29",
      to="2026-10-30",
      absence_type="parental",
      carried_to_run_id=str(november),
    )
    assert result["ok"] is True
    assert [(d["absence_date"], d["carried_to_run_id"]) for d in result["data"]["days"]] == [("2026-10-29", str(november)), ("2026-10-30", str(november))]
    # The run that now reads the days must be calculated again; the booked one keeps what it was calculated with.
    cleared = (await session.execute(text("SELECT salary_run_id, calculation_breakdown IS NULL FROM salary_run_employees"))).all()
    assert dict(tuple(r) for r in cleared) == {october: False, november: True}

  async def test_previews_the_late_days_with_the_run_they_go_to(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid, _, november = await october_paid_november_draft(session, company, user)
    result = await upsert_absence_range(
      session,
      company_id=company,
      employee_id=str(eid),
      from_="2026-10-30",
      to="2026-11-02",
      absence_type="vab",
      carried_to_run_id=str(november),
      dry_run=True,
    )
    assert result["ok"] is True
    assert result["data"]["days"] == [
      {"absence_date": "2026-10-30", "absence_type": "vab", "hours": 8, "carried_to_run_id": str(november)},
      # November's own day: read by November's window, carried nowhere.
      {"absence_date": "2026-11-02", "absence_type": "vab", "hours": 8, "carried_to_run_id": None},
    ]
    assert await absence_rows(session, eid) == 0

  async def test_a_single_day_keeps_the_carry_it_already_has(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid, _, november = await october_paid_november_draft(session, company, user)
    await absence_day(session, company, eid, "2026-10-30", absence_type="parental", carried_to_run_id=november)
    result = await upsert_absence_day(
      session, company_id=company, employee_id=str(eid), day={"absence_date": "2026-10-30", "absence_type": "parental", "hours": 4}
    )
    assert result["ok"] is True
    assert (result["data"]["carried_to_run_id"], result["data"]["hours"]) == (str(november), 4)
