"""Ports of src/app/api/salary/runs/[id]/employees/__tests__/route.test.ts (4 cases) and
runs/[id]/employees/[employeeId]/__tests__/route.test.ts (7 cases). The queued rows are real rows; writes are read
back."""

from decimal import Decimal
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.salary.conftest import anonymous, as_viewer, insert_employee, insert_line_item, insert_run, insert_run_employee
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestAddEmployeeToRun:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    eid = await insert_employee(session, company, user.id)
    assert (await anonymous(app, "POST", f"/salary/runs/{run_id}/employees", json={"employee_id": str(eid)})).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    eid = await insert_employee(session, company, user.id)
    await as_viewer(session, company, user)
    assert (await client.post(f"/salary/runs/{run_id}/employees", json={"employee_id": str(eid)})).status_code == 403

  async def test_returns_400_on_an_invalid_body(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    assert (await client.post(f"/salary/runs/{run_id}/employees", json={"employee_id": "not-a-uuid"})).status_code == 400

  async def test_adds_an_employee_to_a_draft_run_and_returns_201(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    eid = await insert_employee(
      session, company, user.id, employment_degree=100, monthly_salary=30000, salary_type="monthly", tax_table_number=31, tax_column=1
    )

    res = await client.post(f"/salary/runs/{run_id}/employees", json={"employee_id": str(eid)})

    assert res.status_code == 201
    sre = res.json()["data"]["id"]
    line = (
      await session.execute(text("SELECT item_type, description, amount, account_number FROM salary_line_items WHERE salary_run_employee_id = :s"), {"s": sre})
    ).one()
    assert tuple(line) == ("monthly_salary", "Grundlön", Decimal("30000.00"), "7210")


class TestGetRunEmployee:
  async def test_masks_the_embedded_employee(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    stored_pnr = "190203040000"  # synthetic
    run_id = await insert_run(session, company, user.id)
    eid = await insert_employee(session, company, user.id, personnummer=stored_pnr, first_name="Test", last_name="Testsson")
    await insert_run_employee(session, company, run_id, eid, gross_salary=30000)

    res = await client.get(f"/salary/runs/{run_id}/employees/{eid}")

    assert res.status_code == 200
    employee = res.json()["data"]["employee"]
    assert employee["personnummer_masked"] == "19020304-XXXX"
    assert "personnummer" not in employee
    assert "personnummer_last4" not in employee
    assert stored_pnr not in res.text


class TestPatchRunEmployeeMonthlySalary:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    eid = await insert_employee(session, company, user.id)
    res = await anonymous(app, "PATCH", f"/salary/runs/{run_id}/employees/{eid}", json={"monthly_salary": 30000})
    assert res.status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    eid = await insert_employee(session, company, user.id)
    await as_viewer(session, company, user)
    assert (await client.patch(f"/salary/runs/{run_id}/employees/{eid}", json={"monthly_salary": 30000})).status_code == 403

  async def _run(self, session: AsyncSession, company: UUID, user: User, status: str = "draft") -> tuple[UUID, UUID, UUID]:
    run_id = await insert_run(session, company, user.id, status=status)
    eid = await insert_employee(session, company, user.id)
    sre = await insert_run_employee(session, company, run_id, eid, employment_degree=100, salary_type="monthly", monthly_salary=25000)
    await insert_line_item(session, company, sre, item_type="monthly_salary", amount=25000)
    return run_id, eid, sre

  async def test_updates_the_per_run_monthly_salary_while_the_run_is_a_draft(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id, eid, sre = await self._run(session, company, user)

    res = await client.patch(f"/salary/runs/{run_id}/employees/{eid}", json={"monthly_salary": 30000})

    assert res.status_code == 200
    assert res.json()["data"]["monthly_salary"] == 30000
    stored = (await session.execute(text("SELECT monthly_salary FROM salary_run_employees WHERE id = :s"), {"s": sre})).scalar_one()
    base = (await session.execute(text("SELECT amount FROM salary_line_items WHERE salary_run_employee_id = :s"), {"s": sre})).scalar_one()
    assert (stored, base) == (Decimal("30000.00"), Decimal("30000.00"))

  async def test_allows_a_zero_monthly_salary_on_a_draft(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, eid, _ = await self._run(session, company, user)
    res = await client.patch(f"/salary/runs/{run_id}/employees/{eid}", json={"monthly_salary": 0})
    assert res.status_code == 200

  async def test_rejects_a_monthly_salary_edit_when_the_run_is_no_longer_a_draft(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id, eid, _ = await self._run(session, company, user, status="review")
    res = await client.patch(f"/salary/runs/{run_id}/employees/{eid}", json={"monthly_salary": 30000})
    assert res.status_code == 400
    assert "utkast" in res.json()["error"]

  async def test_rejects_mixing_a_salary_edit_with_a_tax_override(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, eid, sre = await self._run(session, company, user)
    res = await client.patch(f"/salary/runs/{run_id}/employees/{eid}", json={"monthly_salary": 30000, "tax_withheld_override": 5000, "reason": "Jämkning"})
    assert res.status_code == 400
    stored = (await session.execute(text("SELECT monthly_salary FROM salary_run_employees WHERE id = :s"), {"s": sre})).scalar_one()
    assert stored == Decimal("25000.00")
