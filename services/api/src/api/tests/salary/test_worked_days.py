"""Port of src/lib/salary/__tests__/worked-days.test.ts (35 cases): the range span helper, the natural-key bulk upsert
(one statement on the unique index), the single-day replace, the 24h-trigger mapping, range deletes with counts, and
the register lock (a run in review/approved/paid/booked that already read the dates refuses the write, dry runs
included).

The TS queued the employee lookup, the register-lock read and the write's answer. Here they are rows (the employee,
an April 2026 run booked through its stored March window) and the database's own refusals: the real 24h cap and hours
CHECK, and a trigger raising 42501 or 57014. `fromCalls()` assertions become the tables a call must not reach renamed
(a query would fail) and "nothing was written" checks. The list's read failure is the register renamed (42P01) and
the failed delete raises XX000, not 08006: an 08 SQLSTATE reads as a lost connection to the driver.
"""

from datetime import date, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.salary.rows import attempt
from api.salary.worked_days import (
  WORKED_DAYS_RANGE_MAX_DAYS,
  assert_worked_days_employee,
  delete_worked_days_range,
  list_worked_days,
  map_worked_days_write_error,
  replace_worked_day,
  upsert_worked_days,
  worked_days_range_span,
)
from api.tests.salary.conftest import count, insert_employee, insert_run, refuse, rename_table
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

UNKNOWN = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
TOTAL_TID = "Total tid (arbete + frånvaro) för 2026-03-02 får inte överstiga 24 timmar"
DAYS: list[dict[str, Any]] = [
  {"work_date": "2026-03-02", "hours": 8, "start_time": "22:00", "end_time": "06:00"},
  {"work_date": "2026-03-03", "hours": 4, "notes": "Halvdag"},
]


async def db_error(session: AsyncSession, sqlstate: str, message: str) -> Any:
  """A DBAPIError the database raised with this SQLSTATE and message."""
  result = await attempt(session, f"DO $$ BEGIN RAISE EXCEPTION '{message}' USING ERRCODE = '{sqlstate}'; END $$")
  assert result.error is not None
  return result.error


async def booked_run_april_reads_march(session: AsyncSession, company: UUID, user: User) -> UUID:
  """April 2026 pay month, booked, reading March (previous_month): locks 2026-03-01..31 only."""
  return await insert_run(
    session, company, user.id, period_month=4, status="booked", deviation_period_start=date(2026, 3, 1), deviation_period_end=date(2026, 3, 31)
  )


async def worked_day(session: AsyncSession, company: UUID, employee_id: UUID, day: str, hours: float = 8) -> UUID:
  return (
    await session.execute(
      text("INSERT INTO salary_worked_days (company_id, employee_id, work_date, hours) VALUES (:c, :e, :d, :h) RETURNING id"),
      {"c": company, "e": employee_id, "d": date.fromisoformat(day), "h": hours},
    )
  ).scalar_one()


async def absence_day(session: AsyncSession, company: UUID, employee_id: UUID, day: str) -> None:
  await session.execute(
    text("INSERT INTO salary_absence_days (company_id, employee_id, absence_date, absence_type, hours) VALUES (:c, :e, :d, 'sick', 8)"),
    {"c": company, "e": employee_id, "d": date.fromisoformat(day)},
  )


async def stored(session: AsyncSession, employee_id: UUID) -> list[dict[str, Any]]:
  result = await session.execute(
    text("SELECT id, work_date, hours, start_time, end_time, notes, salary_run_employee_id FROM salary_worked_days WHERE employee_id = :e ORDER BY work_date"),
    {"e": employee_id},
  )
  return [dict(r) for r in result.mappings()]


def _time(value: Any) -> str | None:
  return None if value is None else value.isoformat()


class TestWorkedDaysRangeSpan:
  def test_counts_inclusive_days(self) -> None:
    assert worked_days_range_span("2026-03-02", "2026-03-02") == 1
    assert worked_days_range_span("2026-03-01", "2026-03-31") == 31

  def test_returns_none_for_inverted_or_unparseable_ranges(self) -> None:
    assert worked_days_range_span("2026-03-08", "2026-03-02") is None
    assert worked_days_range_span("not-a-date", "2026-03-02") is None

  def test_crosses_dst_transitions_without_drift(self) -> None:
    # Swedish DST switch on 2026-03-29.
    assert worked_days_range_span("2026-03-27", "2026-03-31") == 5

  def test_caps_at_one_quarter_plus_buffer(self) -> None:
    assert WORKED_DAYS_RANGE_MAX_DAYS == 92
    assert worked_days_range_span("2026-01-01", "2026-04-02") == 92
    assert worked_days_range_span("2026-01-01", "2026-04-03") == 93


@pytest.mark.asyncio
class TestMapWorkedDaysWriteError:
  async def test_maps_the_24h_cap_trigger_text_to_worked_hours_conflict(self, session: AsyncSession) -> None:
    mapped = map_worked_days_write_error(await db_error(session, "23514", TOTAL_TID))
    assert mapped["code"] == "WORKED_HOURS_CONFLICT"
    assert mapped["details"] == {"message": TOTAL_TID, "pg_code": "23514"}

  async def test_maps_any_other_check_violation_to_validation_error(self, session: AsyncSession) -> None:
    message = 'new row for relation "salary_worked_days" violates check constraint "salary_worked_days_hours_check"'
    assert map_worked_days_write_error(await db_error(session, "23514", message))["code"] == "VALIDATION_ERROR"

  async def test_maps_an_rls_privilege_denial_to_db_permission_denied(self, session: AsyncSession) -> None:
    assert map_worked_days_write_error(await db_error(session, "42501", "permission denied"))["code"] == "DB_PERMISSION_DENIED"

  async def test_keeps_unknown_errors_as_internal_error(self, session: AsyncSession) -> None:
    assert map_worked_days_write_error(await db_error(session, "57014", "statement timeout"))["code"] == "INTERNAL_ERROR"


@pytest.mark.asyncio
class TestAssertWorkedDaysEmployee:
  async def test_scopes_the_lookup_to_the_company_and_returns_the_id(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    assert await assert_worked_days_employee(session, company, str(eid)) == {"ok": True, "data": {"id": str(eid)}}

  async def test_returns_employee_not_found_when_the_employee_is_in_another_company(self, session: AsyncSession, user: User, company: UUID) -> None:
    other = await make_company(session, user)
    eid = await insert_employee(session, other, user.id)
    assert await assert_worked_days_employee(session, company, str(eid)) == {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}


@pytest.mark.asyncio
class TestListWorkedDays:
  async def test_returns_employee_not_found_without_querying_the_register(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "salary_worked_days")
    result = await list_worked_days(session, company_id=company, employee_id=UNKNOWN, from_="2026-03-01", to="2026-03-31")
    assert result == {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}

  async def test_lists_rows_within_the_range_including_the_shift_window(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await session.execute(
      text("INSERT INTO salary_worked_days (company_id, employee_id, work_date, hours, start_time, end_time) VALUES (:c, :e, :d, 8, '22:00', '06:00')"),
      {"c": company, "e": eid, "d": date(2026, 3, 2)},
    )
    await worked_day(session, company, eid, "2026-02-28")
    await worked_day(session, company, eid, "2026-04-01")
    other = await make_company(session, user)
    await worked_day(session, other, await insert_employee(session, other, user.id), "2026-03-02")

    result = await list_worked_days(session, company_id=company, employee_id=str(eid), from_="2026-03-01", to="2026-03-31")
    assert result["ok"] is True
    assert len(result["data"]) == 1
    assert result["data"][0]["start_time"] == "22:00:00"
    assert result["data"][0]["end_time"] == "06:00:00"

  async def test_maps_a_read_failure_to_internal_error_with_the_pg_message(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await rename_table(session, "salary_worked_days")
    result = await list_worked_days(session, company_id=company, employee_id=str(eid), from_="2026-03-01", to="2026-03-31")
    assert result == {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": 'relation "salary_worked_days" does not exist', "pg_code": "42P01"}}


@pytest.mark.asyncio
class TestUpsertWorkedDays:
  async def test_returns_employee_not_found_for_an_unknown_employee(self, session: AsyncSession, company: UUID) -> None:
    result = await upsert_worked_days(session, company_id=company, employee_id=UNKNOWN, days=DAYS)
    assert result == {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}

  async def test_bulk_upserts_every_day_in_one_statement_on_the_unique_index(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    existing = await worked_day(session, company, eid, "2026-03-02", hours=2)

    result = await upsert_worked_days(session, company_id=company, employee_id=str(eid), days=DAYS)
    assert result["ok"] is True
    assert result["data"]["count"] == 2
    assert len(result["data"]["days"]) == 2

    rows = await stored(session, eid)
    # The upsert is the whole write: the 2026-03-02 row is overwritten in place (same id), never deleted and re-inserted.
    assert rows[0]["id"] == existing
    assert [
      {
        "work_date": r["work_date"].isoformat(),
        "hours": r["hours"],
        "notes": r["notes"],
        "salary_run_employee_id": r["salary_run_employee_id"],
        "start_time": _time(r["start_time"]),
        "end_time": _time(r["end_time"]),
      }
      for r in rows
    ] == [
      {"work_date": "2026-03-02", "hours": 8, "notes": None, "salary_run_employee_id": None, "start_time": "22:00:00", "end_time": "06:00:00"},
      {"work_date": "2026-03-03", "hours": 4, "notes": "Halvdag", "salary_run_employee_id": None, "start_time": None, "end_time": None},
    ]

  async def test_dry_run_echoes_the_would_be_rows_without_touching_salary_worked_days(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    result = await upsert_worked_days(session, company_id=company, employee_id=str(eid), days=DAYS, dry_run=True)
    assert result["ok"] is True
    assert result["data"]["count"] == 2
    assert result["data"]["days"][0] == {"work_date": "2026-03-02", "hours": 8, "start_time": "22:00", "end_time": "06:00", "notes": None}
    assert await stored(session, eid) == []

  async def test_refuses_dates_a_booked_run_has_already_read_through_its_stored_window_without_writing(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await insert_employee(session, company, user.id)
    run_id = await booked_run_april_reads_march(session, company, user)
    result = await upsert_worked_days(
      session, company_id=company, employee_id=str(eid), days=[{"work_date": "2026-03-31", "hours": 8}, {"work_date": "2026-04-01", "hours": 8}]
    )
    assert result["ok"] is False
    assert result["code"] == "SALARY_REGISTER_DATES_LOCKED_BY_RUN"
    assert result["details"] == {
      "salary_run_id": str(run_id),
      "status": "booked",
      "period_year": 2026,
      "period_month": 4,
      "deviation_period_start": "2026-03-01",
      "deviation_period_end": "2026-03-31",
      "locked_dates": ["2026-03-31"],
    }
    assert await stored(session, eid) == []

  async def test_reports_the_lock_on_a_dry_run_too(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await booked_run_april_reads_march(session, company, user)
    result = await upsert_worked_days(session, company_id=company, employee_id=str(eid), days=[{"work_date": "2026-03-02", "hours": 8}], dry_run=True)
    assert (result["ok"], result["code"]) == (False, "SALARY_REGISTER_DATES_LOCKED_BY_RUN")

  async def test_does_not_lock_the_pay_month_of_a_run_whose_stored_window_is_the_month_before(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await booked_run_april_reads_march(session, company, user)
    result = await upsert_worked_days(session, company_id=company, employee_id=str(eid), days=[{"work_date": "2026-04-01", "hours": 8}])
    assert result["ok"] is True
    assert len(await stored(session, eid)) == 1

  async def test_returns_count_0_and_skips_the_write_for_an_empty_list(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await rename_table(session, "salary_runs")
    await rename_table(session, "salary_worked_days")
    assert await upsert_worked_days(session, company_id=company, employee_id=str(eid), days=[]) == {"ok": True, "data": {"count": 0, "days": []}}

  async def test_rejects_more_than_the_cap_with_worked_days_range_too_large(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await rename_table(session, "salary_runs")
    await rename_table(session, "salary_worked_days")
    too_many = [{"work_date": (date(2026, 1, 1) + timedelta(days=i)).isoformat(), "hours": 8} for i in range(WORKED_DAYS_RANGE_MAX_DAYS + 1)]
    result = await upsert_worked_days(session, company_id=company, employee_id=str(eid), days=too_many)
    assert (result["ok"], result["code"]) == (False, "WORKED_DAYS_RANGE_TOO_LARGE")
    assert result["details"]["max_days"] == 92

  async def test_rejects_a_duplicate_work_date_with_validation_error_before_writing(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await rename_table(session, "salary_runs")
    await rename_table(session, "salary_worked_days")
    days = [{"work_date": "2026-03-02", "hours": 8}, {"work_date": "2026-03-03", "hours": 8}, {"work_date": "2026-03-02", "hours": 4}]
    result = await upsert_worked_days(session, company_id=company, employee_id=str(eid), days=days)
    assert (result["ok"], result["code"]) == (False, "VALIDATION_ERROR")
    assert result["details"]["duplicate_dates"] == ["2026-03-02"]

  async def test_maps_the_24h_cap_trigger_to_worked_hours_conflict(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await absence_day(session, company, eid, "2026-03-02")
    result = await upsert_worked_days(session, company_id=company, employee_id=str(eid), days=[{"work_date": "2026-03-02", "hours": 20}])
    assert (result["ok"], result["code"]) == (False, "WORKED_HOURS_CONFLICT")
    assert "Total tid" in result["details"]["message"]

  async def test_maps_a_non_24h_check_violation_to_validation_error(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    # 30 h would meet the 24h cap trigger first (it runs before the CHECK): a non-positive day reaches the CHECK.
    result = await upsert_worked_days(session, company_id=company, employee_id=str(eid), days=[{"work_date": "2026-03-02", "hours": -1}])
    assert (result["ok"], result["code"]) == (False, "VALIDATION_ERROR")
    assert "salary_worked_days_hours_check" in result["details"]["message"]

  async def test_maps_an_rls_privilege_denial_to_db_permission_denied(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await refuse(
      session, "salary_worked_days", "BEFORE INSERT", message='new row violates row-level security policy for table "salary_worked_days"', errcode="42501"
    )
    result = await upsert_worked_days(session, company_id=company, employee_id=str(eid), days=[{"work_date": "2026-03-02", "hours": 8}])
    assert (result["ok"], result["code"]) == (False, "DB_PERMISSION_DENIED")
    assert "row-level security" in result["details"]["message"]

  async def test_keeps_unrecognized_db_errors_as_internal_error(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await refuse(session, "salary_worked_days", "BEFORE INSERT", message="canceling statement due to statement timeout", errcode="57014")
    result = await upsert_worked_days(session, company_id=company, employee_id=str(eid), days=[{"work_date": "2026-03-02", "hours": 8}])
    assert (result["ok"], result["code"]) == (False, "INTERNAL_ERROR")


@pytest.mark.asyncio
class TestReplaceWorkedDay:
  async def test_deletes_the_day_then_inserts_the_full_row_returning_the_stored_row(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    previous = await worked_day(session, company, eid, "2026-03-02", hours=2)
    result = await replace_worked_day(
      session, company_id=company, employee_id=str(eid), day={"work_date": "2026-03-02", "hours": 8, "start_time": "22:00", "end_time": "06:00"}
    )
    assert result["ok"] is True
    rows = await stored(session, eid)
    assert len(rows) == 1
    assert rows[0]["id"] != previous
    assert result["data"]["id"] == str(rows[0]["id"])
    assert (rows[0]["hours"], rows[0]["notes"], rows[0]["salary_run_employee_id"], _time(rows[0]["start_time"]), _time(rows[0]["end_time"])) == (
      8,
      None,
      None,
      "22:00:00",
      "06:00:00",
    )

  async def test_stores_null_times_when_the_shift_window_is_omitted(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await replace_worked_day(session, company_id=company, employee_id=str(eid), day={"work_date": "2026-03-02", "hours": 8})
    rows = await stored(session, eid)
    assert (rows[0]["start_time"], rows[0]["end_time"]) == (None, None)

  async def test_maps_the_24h_cap_trigger_on_the_insert_to_worked_hours_conflict(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await absence_day(session, company, eid, "2026-03-02")
    result = await replace_worked_day(session, company_id=company, employee_id=str(eid), day={"work_date": "2026-03-02", "hours": 20})
    assert (result["ok"], result["code"]) == (False, "WORKED_HOURS_CONFLICT")

  async def test_maps_a_failed_delete_to_internal_error_and_never_inserts(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    previous = await worked_day(session, company, eid, "2026-03-02", hours=2)
    await refuse(session, "salary_worked_days", "BEFORE DELETE", message="connection reset", errcode="XX000")
    result = await replace_worked_day(session, company_id=company, employee_id=str(eid), day={"work_date": "2026-03-02", "hours": 8})
    assert (result["ok"], result["code"]) == (False, "INTERNAL_ERROR")
    rows = await stored(session, eid)
    assert [(r["id"], r["hours"]) for r in rows] == [(previous, 2)]

  async def test_refuses_a_day_a_booked_run_has_already_read_neither_delete_nor_insert_runs(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    previous = await worked_day(session, company, eid, "2026-03-02", hours=2)
    run_id = await booked_run_april_reads_march(session, company, user)
    result = await replace_worked_day(session, company_id=company, employee_id=str(eid), day={"work_date": "2026-03-02", "hours": 8})
    assert (result["ok"], result["code"]) == (False, "SALARY_REGISTER_DATES_LOCKED_BY_RUN")
    assert (result["details"]["salary_run_id"], result["details"]["locked_dates"]) == (str(run_id), ["2026-03-02"])
    assert [(r["id"], r["hours"]) for r in await stored(session, eid)] == [(previous, 2)]


@pytest.mark.asyncio
class TestDeleteWorkedDaysRange:
  async def test_deletes_the_range_with_company_and_employee_filters_and_reports_the_count(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    for day in ("2026-03-01", "2026-03-02", "2026-03-31"):
      await worked_day(session, company, eid, day)
    await worked_day(session, company, eid, "2026-04-01")
    colleague = await insert_employee(session, company, user.id, personnummer="198001019876")
    await worked_day(session, company, colleague, "2026-03-02")

    result = await delete_worked_days_range(session, company_id=company, employee_id=str(eid), from_="2026-03-01", to="2026-03-31")
    assert result == {"ok": True, "data": {"deleted_count": 3}}
    assert [r["work_date"].isoformat() for r in await stored(session, eid)] == ["2026-04-01"]
    assert len(await stored(session, colleague)) == 1

  async def test_dry_run_counts_without_deleting(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await worked_day(session, company, eid, "2026-03-02")
    await worked_day(session, company, eid, "2026-03-03")
    result = await delete_worked_days_range(session, company_id=company, employee_id=str(eid), from_="2026-03-01", to="2026-03-31", dry_run=True)
    assert result == {"ok": True, "data": {"deleted_count": 2}}
    assert len(await stored(session, eid)) == 2

  async def test_returns_employee_not_found_without_deleting(self, session: AsyncSession, user: User, company: UUID) -> None:
    other = await make_company(session, user)
    stranger = await insert_employee(session, other, user.id)
    await worked_day(session, other, stranger, "2026-03-02")
    result = await delete_worked_days_range(session, company_id=company, employee_id=str(stranger), from_="2026-03-01", to="2026-03-31")
    assert result == {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}
    assert await count(session, "SELECT count(*) FROM salary_worked_days WHERE employee_id = :e", e=stranger) == 1

  async def test_refuses_a_range_delete_that_overlaps_a_locked_window_computed_from_the_range_in_one_query(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await insert_employee(session, company, user.id)
    await worked_day(session, company, eid, "2026-03-30")
    await worked_day(session, company, eid, "2026-04-02")
    run_id = await booked_run_april_reads_march(session, company, user)
    result = await delete_worked_days_range(session, company_id=company, employee_id=str(eid), from_="2026-03-30", to="2026-04-02")
    assert (result["ok"], result["code"]) == (False, "SALARY_REGISTER_DATES_LOCKED_BY_RUN")
    assert (result["details"]["salary_run_id"], result["details"]["locked_dates"]) == (str(run_id), ["2026-03-30", "2026-03-31"])
    assert len(await stored(session, eid)) == 2
