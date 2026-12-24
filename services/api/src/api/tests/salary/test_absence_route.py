"""Port of src/app/api/salary/employees/[id]/absence/__tests__/route.test.ts (11 cases): POST
/salary/employees/{id}/absence through the real route.

The TS queued the employee lookup, the register-lock lookup and the upsert answer; here the employee and the
locking run are rows, and the queued upsert errors are statements the database refuses (a trigger raising 42501 for
the privilege denial; the real 24h-cap trigger for the hours conflict).
"""

from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.salary.conftest import anonymous, as_viewer, count, insert_employee, insert_run, insert_run_employee, refuse
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BODY = {"absence_date": "2026-07-01", "absence_type": "sick", "hours": 8}


async def _absence_rows(session: AsyncSession, employee_id: UUID) -> int:
  return await count(session, "SELECT count(*) FROM salary_absence_days WHERE employee_id = :e", e=employee_id)


LATE_DAY = {"absence_date": "2026-10-19", "absence_type": "parental", "hours": 8}


async def _october_paid_november_draft(session: AsyncSession, user: User, company: UUID) -> tuple[UUID, tuple[UUID, UUID]]:
  """An employee paid monthly in October (booked) and on November's draft: the employee, and November's run and payslip."""
  eid = await insert_employee(session, company, user.id, monthly_salary=30000)
  october = await insert_run(session, company, user.id, period_month=10, status="booked")
  november = await insert_run(session, company, user.id, period_month=11)
  await insert_run_employee(session, company, october, eid)
  return eid, (november, await insert_run_employee(session, company, november, eid))


class TestPostAbsence:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    assert (await anonymous(app, "POST", f"/salary/employees/{eid}/absence", json=BODY)).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await as_viewer(session, company, user)
    assert (await client.post(f"/salary/employees/{eid}/absence", json=BODY)).status_code == 403

  async def test_upserts_an_absence_day(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    res = await client.post(f"/salary/employees/{eid}/absence", json=BODY)
    assert res.status_code == 201
    data = res.json()["data"]
    assert (data["absence_date"], data["absence_type"], data["hours"]) == ("2026-07-01", "sick", 8)
    assert await _absence_rows(session, eid) == 1

  async def test_takes_one_scheduled_day_when_the_hours_are_left_out(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id, hours_per_week=40, workdays_per_week=4)
    res = await client.post(f"/salary/employees/{eid}/absence", json={"absence_date": "2026-07-01", "absence_type": "sick"})
    assert res.status_code == 201
    assert res.json()["data"]["hours"] == 10

  async def test_returns_400_for_hours_above_a_day(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    assert (await client.post(f"/salary/employees/{eid}/absence", json={**BODY, "hours": 25})).status_code == 400

  async def test_returns_404_when_the_employee_is_not_in_the_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/salary/employees/00000000-0000-4000-8000-000000000001/absence", json=BODY)
    assert res.status_code == 404

  async def test_does_not_leak_raw_pg_text_for_db_failures_42501(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await refuse(
      session,
      "salary_absence_days",
      when="BEFORE INSERT",
      message='new row violates row-level security policy for table "salary_absence_franvaro_audit"',
      errcode="42501",
    )
    res = await client.post(f"/salary/employees/{eid}/absence", json={**BODY, "absence_type": "parental"})
    assert res.status_code == 500
    body = res.json()
    assert body["code"] == "DB_PERMISSION_DENIED"
    assert "row-level security" not in body["error"]
    assert "behörighetsfel" in body["error"]

  async def test_passes_the_24h_cap_trigger_detail_through(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await refuse(
      session, "salary_absence_days", when="BEFORE INSERT", message="Total tid (arbete + frånvaro) för 2026-07-01 får inte överstiga 24 timmar", errcode="23514"
    )
    res = await client.post(f"/salary/employees/{eid}/absence", json={**BODY, "hours": 20})
    assert res.status_code == 409
    body = res.json()
    assert body["code"] == "ABSENCE_HOURS_CONFLICT"
    assert "Total tid" in body["error"]

  async def test_409_with_the_run_when_a_calculated_run_already_read_the_date(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await insert_employee(session, company, user.id)
    run_id = await insert_run(session, company, user.id, period_year=2026, period_month=7, status="review")
    res = await client.post(f"/salary/employees/{eid}/absence", json=BODY)
    assert res.status_code == 409
    body = res.json()
    assert body["code"] == "SALARY_REGISTER_DATES_LOCKED_BY_RUN"
    assert "lönekörning 2026-07 (beräknad)" in body["error"]
    assert "Återställ den till utkast" in body["error"]
    assert body["details"]["salary_run_id"] == str(run_id)
    assert body["details"]["locked_dates"] == ["2026-07-01"]
    # Nothing was written.
    assert await _absence_rows(session, eid) == 0

  async def test_refuses_a_late_day_outside_a_payslip_and_says_where_it_is_registered(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid, _ = await _october_paid_november_draft(session, user, company)
    res = await client.post(f"/salary/employees/{eid}/absence", json=LATE_DAY)
    assert res.status_code == 409
    body = res.json()
    assert body["code"] == "SALARY_REGISTER_DATES_LOCKED_BY_RUN"
    assert "2026-11 (utkast)" in body["error"]
    assert "kalendern på lönebeskedet" in body["error"]
    assert body["details"]["reason"] == "late_day_needs_later_run"
    assert await _absence_rows(session, eid) == 0

  async def test_carries_a_late_day_registered_from_a_draft_payslips_calendar_to_that_payslips_run(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid, (november, payslip) = await _october_paid_november_draft(session, user, company)
    res = await client.post(f"/salary/employees/{eid}/absence", json={**LATE_DAY, "salary_run_employee_id": str(payslip)})
    assert res.status_code == 201
    assert (res.json()["data"]["absence_date"], res.json()["data"]["carried_to_run_id"]) == ("2026-10-19", str(november))
