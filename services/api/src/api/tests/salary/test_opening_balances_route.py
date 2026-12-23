"""Port of src/app/api/salary/employees/[id]/opening-balances/__tests__/route.test.ts (8 cases): the GET reports the
booked-run lock at the top level even before a balances row exists (crm#1788), else the panel renders an editable form
for a save the PUT answers 409. Plus the port's own round trip and the malformed id's registry 404."""

from datetime import date
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.salary.conftest import anonymous, count, insert_employee, insert_run, insert_run_employee, rename_table, row
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CUTOVER = f"{date.today().year}-01-01"


class TestOpeningBalances:
  async def test_get_answers_null_when_nothing_is_set(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id, employment_start=date(2020, 1, 1))
    res = await client.get(f"/salary/employees/{eid}/opening-balances")
    assert res.status_code == 200
    assert res.json() == {"data": None, "locked": False, "locked_by_run_id": None}

  async def test_put_then_get_round_trips_the_row(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id, employment_start=date(2020, 1, 1))
    res = await client.put(f"/salary/employees/{eid}/opening-balances", json={"cutover_date": CUTOVER, "ytd_gross": 100000.005, "ytd_tax": 30000})
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["ytd_gross"] == 100000.01
    assert data["locked"] is False
    assert data["locked_by_run_id"] is None
    got = (await client.get(f"/salary/employees/{eid}/opening-balances")).json()["data"]
    assert got["employee_opening_balances_id"] == data["employee_opening_balances_id"]
    assert got["cutover_date"] == CUTOVER

  async def test_put_refuses_an_employee_locked_by_a_booked_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id, employment_start=date(2020, 1, 1))
    run_id = await insert_run(session, company, user.id, period_year=2020, period_month=3, status="booked")
    await insert_run_employee(session, company, run_id, eid)
    res = await client.put(f"/salary/employees/{eid}/opening-balances", json={"cutover_date": CUTOVER})
    assert res.status_code == 409
    assert res.json() == {"error": f"Locked by booked salary run {run_id}.", "code": "OPENING_BALANCES_LOCKED"}

  async def test_unknown_employee_is_the_registry_404(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get("/salary/employees/00000000-0000-4000-8000-000000000001/opening-balances")
    assert res.status_code == 404
    assert res.json()["code"] == "EMPLOYEE_NOT_FOUND"

  async def test_a_malformed_employee_id_is_the_registry_404(self, client: httpx.AsyncClient, company: UUID) -> None:
    for res in (
      await client.get("/salary/employees/emp-1/opening-balances"),
      await client.put("/salary/employees/emp-1/opening-balances", json={"cutover_date": CUTOVER}),
    ):
      assert res.status_code == 404

  async def test_get_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    assert (await anonymous(app, "GET", f"/salary/employees/{eid}/opening-balances")).status_code == 401

  async def test_get_returns_the_stored_row_with_its_lock_state_at_the_top_level_too(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await insert_employee(session, company, user.id, employment_start=date(2020, 1, 1))
    assert (await client.put(f"/salary/employees/{eid}/opening-balances", json={"cutover_date": CUTOVER})).status_code == 200
    body = (await client.get(f"/salary/employees/{eid}/opening-balances")).json()
    assert (body["data"]["locked"], body["locked"], body["locked_by_run_id"]) == (False, False, None)

    run = await insert_run(session, company, user.id, status="booked")
    await insert_run_employee(session, company, run, eid)
    body = (await client.get(f"/salary/employees/{eid}/opening-balances")).json()
    assert (body["data"]["locked"], body["locked"], body["locked_by_run_id"]) == (True, True, str(run))

  async def test_get_reports_the_booked_run_lock_when_no_balances_row_exists_yet(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await insert_employee(session, company, user.id)
    run = await insert_run(session, company, user.id, status="booked")
    await insert_run_employee(session, company, run, eid)
    res = await client.get(f"/salary/employees/{eid}/opening-balances")
    assert res.status_code == 200
    assert res.json() == {"data": None, "locked": True, "locked_by_run_id": str(run)}

  async def test_get_reports_unlocked_when_no_row_exists_and_no_run_is_booked(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await insert_employee(session, company, user.id)
    await insert_run_employee(session, company, await insert_run(session, company, user.id, status="approved"), eid)
    res = await client.get(f"/salary/employees/{eid}/opening-balances")
    assert res.json() == {"data": None, "locked": False, "locked_by_run_id": None}

  async def test_get_returns_500_when_the_lock_lookup_fails(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await rename_table(session, "salary_run_employees")
    assert (await client.get(f"/salary/employees/{eid}/opening-balances")).status_code == 500

  async def test_put_returns_400_for_a_cutover_date_that_is_not_the_first_of_a_month(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await insert_employee(session, company, user.id, employment_start=date(2020, 1, 1))
    res = await client.put(f"/salary/employees/{eid}/opening-balances", json={"cutover_date": f"{date.today().year}-01-15"})
    assert res.status_code == 400
    assert await count(session, "SELECT count(*) FROM employee_opening_balances WHERE employee_id = :e", e=eid) == 0

  async def test_put_clears_the_calculation_of_a_draft_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id, employment_start=date(2020, 1, 1))
    sre = await insert_run_employee(session, company, await insert_run(session, company, user.id), eid, calculation_breakdown='{"steps": []}')
    assert (await client.put(f"/salary/employees/{eid}/opening-balances", json={"cutover_date": CUTOVER})).status_code == 200
    assert (await row(session, "salary_run_employees", sre))["calculation_breakdown"] is None
