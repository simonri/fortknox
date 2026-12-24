"""Ports of src/app/api/salary/runs/[id]/employees/__tests__/route.test.ts (4 cases) and
runs/[id]/employees/[employeeId]/__tests__/route.test.ts (24 cases). The queued rows are real rows; writes are read
back."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.salary.conftest import (
  anonymous,
  as_viewer,
  insert_employee,
  insert_line_item,
  insert_row,
  insert_run,
  insert_run_employee,
  refuse,
  row,
  skip_writes,
)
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
    assert tuple(line) == ("monthly_salary", "Grundlön", Decimal("30000.00"), None)


UNKNOWN = "00000000-0000-4000-8000-000000000001"


class TestGetRunEmployee:
  async def test_answers_404_for_ids_that_are_not_uuids(self, client: httpx.AsyncClient, company: UUID) -> None:
    for url, code in (
      (f"/salary/runs/new/employees/{UNKNOWN}", "SALARY_RUN_NOT_FOUND"),
      (f"/salary/runs/{UNKNOWN}/employees/new", "SALARY_RUN_EMPLOYEE_NOT_FOUND"),
    ):
      res = await client.get(url)
      assert (res.status_code, res.json()["error"]["code"]) == (404, code)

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


class TestPatchRunEmployeeHours:
  """Hourly total hours (accounted#1)."""

  async def _run(self, session: AsyncSession, company: UUID, user: User, salary_type: str = "hourly") -> tuple[str, UUID, UUID, UUID]:
    run_id = await insert_run(session, company, user.id, period_month=9)
    eid = await insert_employee(session, company, user.id, salary_type=salary_type, hourly_rate=Decimal("187.5"))
    sre = await insert_run_employee(session, company, run_id, eid, salary_type=salary_type, monthly_salary=0, calculation_breakdown='{"a": 1}')
    lid = await insert_line_item(session, company, sre, item_type="hourly_salary", description="Timlön", amount=0)
    return f"/salary/runs/{run_id}/employees/{eid}", eid, sre, lid

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    url, *_ = await self._run(session, company, user)
    assert (await anonymous(app, "PATCH", url, json={"hours_worked": 26})).status_code == 401

  async def test_returns_400_for_hours_outside_0_to_744(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    url, _, sre, _ = await self._run(session, company, user)
    for hours in (-1, 745):
      assert (await client.patch(url, json={"hours_worked": hours})).status_code == 400
    assert (await row(session, "salary_run_employees", sre))["hours_worked"] is None

  async def test_returns_400_when_both_fields_are_sent(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    url, _, sre, _ = await self._run(session, company, user)
    assert (await client.patch(url, json={"monthly_salary": 30000, "hours_worked": 26})).status_code == 400
    stored = await row(session, "salary_run_employees", sre)
    assert (stored["hours_worked"], stored["monthly_salary"]) == (None, 0)

  async def test_returns_404_when_the_run_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(f"/salary/runs/{UNKNOWN}/employees/{UNKNOWN}", json={"hours_worked": 26})).status_code == 404

  async def test_sets_the_total_on_the_run_row_and_prices_the_timlon_line(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    url, _, sre, lid = await self._run(session, company, user)
    res = await client.patch(url, json={"hours_worked": 26})
    assert res.status_code == 200
    assert (res.json()["data"]["hours_worked"], res.json()["data"]["salary_type"]) == (26, "hourly")
    stored = await row(session, "salary_run_employees", sre)
    assert (stored["hours_worked"], stored["calculation_breakdown"]) == (26, None)
    line = await row(session, "salary_line_items", lid)
    assert (line["amount"], line["quantity"], line["unit_price"]) == (4875, 26, Decimal("187.5"))

  async def test_refuses_with_409_when_the_period_has_days_in_the_calendar(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    url, eid, sre, _ = await self._run(session, company, user)
    for day, hours in ((1, 8), (2, 6)):
      await insert_row(session, "salary_worked_days", {"company_id": company, "employee_id": eid, "work_date": date(2026, 9, day), "hours": hours})
    res = await client.patch(url, json={"hours_worked": 30})
    assert (res.status_code, res.json()["code"]) == (409, "SALARY_RUN_HOURS_FROM_CALENDAR")
    assert "kalendern" in res.json()["error"]
    assert (await row(session, "salary_run_employees", sre))["hours_worked"] is None

  async def test_refuses_hours_for_a_monthly_paid_employee_by_its_own_reason(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    url, *_ = await self._run(session, company, user, salary_type="monthly")
    res = await client.patch(url, json={"hours_worked": 26})
    assert (res.status_code, res.json()["code"]) == (400, "SALARY_RUN_SALARY_FIELD_MISMATCH")
    assert "timavlönade" in res.json()["error"]


class TestPatchRunEmployeeOverride:
  """The review step's tax and avgifter overrides."""

  OVERRIDE = {"tax_withheld_override": 9000, "reason": "test"}
  CALCULATED = {
    "gross_salary": 30000,
    "tax_withheld": 7000,
    "net_salary": 23000,
    "avgifter_amount": 9426,
    "avgifter_basis": 30000,
    "vacation_accrual": 3600,
    "vacation_accrual_avgifter": Decimal("1131.12"),
  }

  async def _run(self, session: AsyncSession, company: UUID, user: User, status: str = "review") -> tuple[str, UUID, UUID]:
    run_id = await insert_run(session, company, user.id, status=status)
    eid = await insert_employee(session, company, user.id, f_skatt_status="a_skatt")
    sre = await insert_run_employee(session, company, run_id, eid, **self.CALCULATED)
    return f"/salary/runs/{run_id}/employees/{eid}", run_id, sre

  async def _untouched(self, session: AsyncSession, sre: UUID) -> None:
    stored = await row(session, "salary_run_employees", sre)
    assert (stored["tax_withheld_override"], stored["avgifter_amount_override"], stored["avgifter_basis_override"]) == (None, None, None)

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    url, *_ = await self._run(session, company, user)
    assert (await anonymous(app, "PATCH", url, json=self.OVERRIDE)).status_code == 401

  async def test_returns_404_when_the_run_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(f"/salary/runs/{UNKNOWN}/employees/{UNKNOWN}", json=self.OVERRIDE)).status_code == 404

  async def test_refuses_an_override_outside_review(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    url, _, sre = await self._run(session, company, user, status="draft")
    assert (await client.patch(url, json=self.OVERRIDE)).status_code == 400
    await self._untouched(session, sre)

  async def test_refuses_an_avgiftsunderlag_of_0_without_an_avgift_of_0(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    url, _, sre = await self._run(session, company, user)
    amounts: list[dict[str, Any]] = [{"avgifter_amount_override": None}, {"avgifter_amount_override": 141.39}, {}]
    for amount in amounts:
      res = await client.patch(url, json={"avgifter_basis_override": 0, "reason": "Under 1 000 kr i år", **amount})
      assert res.status_code == 400
      assert "Sätt även arbetsgivaravgifterna till 0 kr" in res.text
    await self._untouched(session, sre)

  async def test_refuses_a_partial_avgiftsunderlag_above_0(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    url, _, sre = await self._run(session, company, user)
    amounts: list[dict[str, Any]] = [{}, {"avgifter_amount_override": None}, {"avgifter_amount_override": 9426}]
    for amount in amounts:
      res = await client.patch(url, json={"avgifter_basis_override": 30000, "reason": "Delvis underlag", **amount})
      assert res.status_code == 400
      assert "Ett delvis underlag går inte att redovisa i arbetsgivardeklarationen" in res.text
    await self._untouched(session, sre)

  async def test_accepts_the_no_underlag_switch_and_clearing_it(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    url, _, sre = await self._run(session, company, user)
    for value, reason in ((0, "Under 1 000 kr i år"), (None, None)):
      res = await client.patch(url, json={"avgifter_basis_override": value, "avgifter_amount_override": value, "reason": reason})
      assert res.status_code == 200
      stored = await row(session, "salary_run_employees", sre)
      assert (stored["avgifter_basis_override"], stored["avgifter_amount_override"]) == (value, value)

  async def test_refreshes_the_stored_run_totals_from_the_effective_figures(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    url, run_id, _ = await self._run(session, company, user)
    second = await insert_employee(session, company, user.id, personnummer="199001011234", f_skatt_status="a_skatt")
    figures = {
      "gross_salary": 20000,
      "tax_withheld": 4000,
      "net_salary": 16000,
      "avgifter_amount": 6284,
      "vacation_accrual": 2400,
      "vacation_accrual_avgifter": Decimal("754.08"),
    }
    await insert_run_employee(session, company, run_id, second, **figures)

    res = await client.patch(url, json={"tax_withheld_override": 9000, "avgifter_amount_override": 0, "avgifter_basis_override": 0, "reason": "test"})

    assert res.status_code == 200
    data = res.json()["data"]
    assert data["tax_withheld_override"] == 9000
    # tax 9000 + 4000; net 23000 - 2000 + 16000; avgifter 0 + 6284; cost 30000 + 0 + 3600 + 1131.12 + 20000 + 6284 + 2400 + 754.08
    expected = {"total_tax": 13000, "total_net": 37000, "total_avgifter": 6284, "total_employer_cost": 64169.2}
    assert data["run_totals"] == expected
    stored = await row(session, "salary_runs", run_id)
    assert {k: float(stored[k]) for k in expected} == expected

  async def test_keeps_the_saved_override_when_the_run_left_review_before_the_totals_write(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    url, _, sre = await self._run(session, company, user)
    await skip_writes(session, "salary_runs")  # the totals update matches no review run
    res = await client.patch(url, json=self.OVERRIDE)
    assert res.status_code == 200
    assert res.json()["data"]["run_totals"] is None
    assert (await row(session, "salary_run_employees", sre))["tax_withheld_override"] == 9000

  async def test_does_not_fail_the_request_when_the_totals_refresh_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    url, _, sre = await self._run(session, company, user)
    await refuse(session, "salary_runs", message="statement timeout", errcode="57014")
    res = await client.patch(url, json=self.OVERRIDE)
    assert res.status_code == 200
    assert (res.json()["data"]["tax_withheld_override"], res.json()["data"]["run_totals"]) == (9000, None)
    assert (await row(session, "salary_run_employees", sre))["tax_withheld_override"] == 9000
