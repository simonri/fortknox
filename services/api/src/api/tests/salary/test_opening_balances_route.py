"""GET/PUT /salary/employees/{id}/opening-balances (src/app/api/salary/employees/[id]/opening-balances/route.ts has no
route test in Accounted; these cases pin the port's own wiring: the empty state, the round trip, the booked-run lock
and the registry envelope)."""

from datetime import date
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.salary.conftest import insert_employee, insert_run, insert_run_employee
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CUTOVER = f"{date.today().year}-01-01"


class TestOpeningBalances:
  async def test_get_answers_null_when_nothing_is_set(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id, employment_start=date(2020, 1, 1))
    res = await client.get(f"/salary/employees/{eid}/opening-balances")
    assert res.status_code == 200
    assert res.json() == {"data": None}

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
