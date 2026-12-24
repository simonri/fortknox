"""Ports of src/app/api/salary/premium-rules/__tests__/route.test.ts (13 cases) and
src/app/api/salary/premium-rules/[id]/__tests__/route.test.ts (12 cases). The TS queued the table's answers; here the rules,
the employees and the foreign key from a payslip line are real."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.salary.conftest import anonymous, as_viewer, count, insert_employee, insert_line_item, insert_row, insert_run, insert_run_employee, row
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/salary/premium-rules"
VALID = {
  "name": "OB kvall",
  "day_of_week": [1, 2, 3, 4, 5],
  "start_time": "18:00",
  "end_time": "22:00",
  "premium_percent": 50,
  "valid_from": "2026-01-01",
  "item_type": "ob_weekday_evening",
}


async def insert_rule(session: AsyncSession, company: UUID, **values: Any) -> UUID:
  from datetime import date, time

  return await insert_row(
    session,
    "shift_premium_rules",
    {
      "company_id": company,
      "name": "OB natt",
      "applies_to_all_employees": True,
      "day_of_week": [5, 1, 2, 3, 4],
      "start_time": time(22),
      "end_time": time(6),
      "amount_form": "percent_of_hourly",
      "premium_percent": 70,
      "valid_from": date(2026, 1, 1),
      "item_type": "ob_night",
      "priority": 10,
      **values,
    },
  )


async def rules(session: AsyncSession, company: UUID) -> int:
  return await count(session, "SELECT count(*) FROM shift_premium_rules WHERE company_id = :c", c=company)


class TestList:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", URL)).status_code == 401

  async def test_lists_active_rules_with_hh_mm_times_and_numeric_percent(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    rule = await insert_rule(session, company)
    await insert_rule(session, company, name="Avstängd", is_active=False)
    await insert_rule(session, await make_company(session, user, active=False), name="Annat bolag")
    response = await client.get(URL)
    assert response.status_code == 200
    # The engine's set: the company's active rules only.
    [listed] = response.json()["data"]
    assert listed["id"] == str(rule)
    assert (listed["start_time"], listed["end_time"], listed["premium_percent"]) == ("22:00", "06:00", 70)
    assert (listed["day_of_week"], listed["applies_to_employee_ids"], listed["valid_from"]) == ([1, 2, 3, 4, 5], [], "2026-01-01")

  async def test_includes_inactive_rules_on_request(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await insert_rule(session, company, name="Lägre", priority=1)
    await insert_rule(session, company, is_active=False)
    response = await client.get(URL, params={"include_inactive": "true"})
    # The highest priority first.
    assert [(r["name"], r["is_active"]) for r in response.json()["data"]] == [("OB natt", False), ("Lägre", True)]


class TestCreate:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", URL, json=VALID)).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await as_viewer(session, company, user)
    assert (await client.post(URL, json=VALID)).status_code == 403

  async def test_returns_400_on_an_invalid_time(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(URL, json={**VALID, "start_time": "25:00"})).status_code == 400

  async def test_returns_400_when_scope_is_inconsistent(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post(URL, json={**VALID, "applies_to_all_employees": True, "applies_to_employee_ids": [str(uuid4())]})
    assert response.status_code == 400
    assert "applies_to_employee_ids" in [e["field"] for e in response.json()["errors"]]

  async def test_creates_a_company_wide_rule(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    response = await client.post(URL, json={**VALID, "day_of_week": [5, 4, 3, 2, 1]})
    assert response.status_code == 201
    created = response.json()["data"]
    assert (created["start_time"], created["day_of_week"], created["priority"], created["is_active"]) == ("18:00", [1, 2, 3, 4, 5], 0, True)
    stored = await row(session, "shift_premium_rules", created["id"])
    assert (stored["company_id"], stored["created_by"], stored["applies_to_all_employees"]) == (company, user.id, True)

  async def test_verifies_named_employees_belong_to_the_company_and_404s_otherwise(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    mine = str(await insert_employee(session, company, user.id))
    foreign = str(await insert_employee(session, await make_company(session, user, active=False), user.id))
    response = await client.post(URL, json={**VALID, "applies_to_all_employees": False, "applies_to_employee_ids": [mine, foreign]})
    assert response.status_code == 404
    error = response.json()["error"]
    assert (error["code"], error["details"]["missing_employee_ids"]) == ("SHIFT_PREMIUM_RULE_EMPLOYEE_NOT_FOUND", [foreign])
    assert await rules(session, company) == 0

  async def test_returns_400_when_a_monthly_divisor_rule_also_carries_a_percent(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post(URL, json={**VALID, "amount_form": "monthly_divisor", "monthly_divisor": 480})
    assert response.status_code == 400
    assert "premium_percent" in [e["field"] for e in response.json()["errors"]]

  async def test_returns_400_without_valid_from(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(URL, json={k: v for k, v in VALID.items() if k != "valid_from"})).status_code == 400

  async def test_creates_a_monthly_divisor_rule_with_its_validity(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    body = {k: v for k, v in VALID.items() if k != "premium_percent"}
    response = await client.post(URL, json={**body, "amount_form": "monthly_divisor", "monthly_divisor": 480, "valid_to": "2027-03-31"})
    assert response.status_code == 201
    created = response.json()["data"]
    assert (created["amount_form"], created["monthly_divisor"], created["premium_percent"], created["valid_to"]) == (
      "monthly_divisor",
      480,
      None,
      "2027-03-31",
    )

  async def test_creates_a_named_employee_rule_when_every_id_is_in_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    ids = [str(await insert_employee(session, company, user.id, personnummer=p)) for p in ("190203040000", "190203050009")]
    response = await client.post(URL, json={**VALID, "applies_to_all_employees": False, "applies_to_employee_ids": ids})
    assert response.status_code == 201
    assert response.json()["data"]["applies_to_employee_ids"] == ids

  async def test_refuses_an_hourly_paid_employee_on_a_monthly_divisor_rule(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    """The form divides the månadslön, which an hourly-paid employee does not have."""
    hourly = str(await insert_employee(session, company, user.id, salary_type="hourly", hourly_rate=200))
    body = {k: v for k, v in VALID.items() if k != "premium_percent"}
    named = {"applies_to_all_employees": False, "applies_to_employee_ids": [hourly]}
    response = await client.post(URL, json={**body, **named, "amount_form": "monthly_divisor", "monthly_divisor": 480})
    error = response.json()["error"]
    assert (error["code"], error["details"]["hourly_employee_ids"]) == ("SHIFT_PREMIUM_RULE_HOURLY_EMPLOYEE", [hourly])

  async def test_a_new_rule_makes_the_open_runs_calculation_stale(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    run_id = await insert_run(session, company, user.id, calculation_params="{}")
    sre = await insert_run_employee(session, company, run_id, await insert_employee(session, company, user.id), calculation_breakdown='{"steps": []}')
    assert (await client.post(URL, json=VALID)).status_code == 201
    assert (await row(session, "salary_run_employees", sre))["calculation_breakdown"] is None


class TestUpdate:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", f"{URL}/{uuid4()}", json={"name": "x"})).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    rule = await insert_rule(session, company)
    await as_viewer(session, company, user)
    assert (await client.patch(f"{URL}/{rule}", json={"name": "x"})).status_code == 403

  async def test_returns_400_on_an_empty_body(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    assert (await client.patch(f"{URL}/{await insert_rule(session, company)}", json={})).status_code == 400

  async def test_returns_400_when_the_patch_carries_the_field_of_another_form(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    rule = await insert_rule(session, company)
    response = await client.patch(f"{URL}/{rule}", json={"sek_per_hour": 27.59})
    assert (response.status_code, response.json()["error"]["code"]) == (400, "SHIFT_PREMIUM_RULE_FORM_INVALID")
    assert (await row(session, "shift_premium_rules", rule))["sek_per_hour"] is None

  async def test_returns_404_when_the_rule_is_not_in_the_company(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    foreign = await insert_rule(session, await make_company(session, user, active=False))
    for rule in (foreign, "rule-1"):
      response = await client.patch(f"{URL}/{rule}", json={"name": "x"})
      assert (response.status_code, response.json()["error"]["code"]) == (404, "SHIFT_PREMIUM_RULE_NOT_FOUND")
    assert (await row(session, "shift_premium_rules", foreign))["name"] == "OB natt"

  async def test_rejects_a_one_field_patch_that_leaves_the_rule_applying_to_nobody(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    rule = await insert_rule(session, company)
    response = await client.patch(f"{URL}/{rule}", json={"applies_to_all_employees": False})
    assert (response.status_code, response.json()["error"]["code"]) == (400, "SHIFT_PREMIUM_RULE_SCOPE_INVALID")
    assert (await row(session, "shift_premium_rules", rule))["applies_to_all_employees"] is True

  async def test_updates_the_percent(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    rule = await insert_rule(session, company)
    response = await client.patch(f"{URL}/{rule}", json={"premium_percent": 75})
    assert response.status_code == 200
    assert (response.json()["data"]["premium_percent"], response.json()["data"]["end_time"]) == (75, "06:00")
    assert (await row(session, "shift_premium_rules", rule))["premium_percent"] == 75

  async def test_an_amount_form_switches_the_form_and_clears_the_other_fields(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    """An amount patch writes the whole form."""
    rule = await insert_rule(session, company, hourly_divisor=165)
    response = await client.patch(f"{URL}/{rule}", json={"amount_form": "sek_per_hour", "sek_per_hour": 27.59})
    assert response.status_code == 200
    data = response.json()["data"]
    assert [data[k] for k in ("amount_form", "premium_percent", "monthly_divisor", "sek_per_hour", "hourly_divisor")] == [
      "sek_per_hour",
      None,
      None,
      27.59,
      None,
    ]

  async def test_rejects_a_valid_to_before_the_stored_valid_from(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    response = await client.patch(f"{URL}/{await insert_rule(session, company)}", json={"valid_to": "2025-12-31"})
    assert (response.status_code, response.json()["error"]["code"]) == (400, "SHIFT_PREMIUM_RULE_VALIDITY_INVALID")

  async def test_narrows_scope_to_named_employees_after_verifying_them(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    rule, employee = await insert_rule(session, company), str(await insert_employee(session, company, user.id))
    response = await client.patch(f"{URL}/{rule}", json={"applies_to_all_employees": False, "applies_to_employee_ids": [employee]})
    assert response.status_code == 200
    assert response.json()["data"]["applies_to_employee_ids"] == [employee]


class TestDelete:
  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    rule = await insert_rule(session, company)
    await as_viewer(session, company, user)
    assert (await client.delete(f"{URL}/{rule}")).status_code == 403

  async def test_returns_404_when_nothing_was_deleted(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    foreign = await insert_rule(session, await make_company(session, user, active=False))
    assert (await client.delete(f"{URL}/{foreign}")).status_code == 404
    assert await count(session, "SELECT count(*) FROM shift_premium_rules WHERE id = :r", r=foreign) == 1

  async def test_deletes_the_rule(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    rule = await insert_rule(session, company)
    response = await client.delete(f"{URL}/{rule}")
    assert (response.status_code, response.json()["data"]) == (200, {"id": str(rule), "deleted": True, "deactivated": False})
    assert await rules(session, company) == 0

  async def test_switches_off_a_rule_a_payslip_line_derives_from_instead_of_deleting_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    rule = await insert_rule(session, company)
    run_id = await insert_run(session, company, user.id)
    sre = await insert_run_employee(session, company, run_id, await insert_employee(session, company, user.id))
    line = await insert_line_item(session, company, sre, item_type="ob_night", source_premium_rule_id=rule, premium_basis="{}")
    response = await client.delete(f"{URL}/{rule}")
    assert (response.status_code, response.json()["data"]) == (200, {"id": str(rule), "deleted": False, "deactivated": True})
    assert (await row(session, "shift_premium_rules", rule))["is_active"] is False
    assert (await row(session, "salary_line_items", line))["source_premium_rule_id"] == rule
