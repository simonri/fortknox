"""Ports of src/app/api/salary/employees/[id]/recurring-lines/__tests__/route.test.ts (20 cases) and
recurring-lines/[lineId]/__tests__/route.test.ts (13 cases).

Queued answers become rows; a queued write error is a trigger raising that SQLSTATE (the real NO ACTION foreign key
for the 23503 fallback), a failed read is the table renamed away. The "writes exactly the patchable columns" case
compares the row before and after.
"""

from datetime import date
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.salary.conftest import (
  anonymous,
  as_viewer,
  count,
  insert_employee,
  insert_line_item,
  insert_row,
  insert_run,
  insert_run_employee,
  refuse,
  rename_table,
  row,
)
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

VALID_LINE = {"item_type": "gross_deduction_other", "description": "Förmånscykel bruttolöneavdrag", "amount": -670.17, "valid_from": "2026-01-01"}
UNKNOWN = "00000000-0000-4000-8000-000000000001"


async def line(session: AsyncSession, company: UUID, user: User, employee_id: UUID, **values: Any) -> UUID:
  return await insert_row(
    session,
    "employee_recurring_lines",
    {
      "employee_id": employee_id,
      "company_id": company,
      "user_id": user.id,
      "item_type": "gross_deduction_other",
      "description": "Förmånscykel",
      "amount": -670.17,
      "valid_from": date(2026, 1, 1),
      **values,
    },
  )


async def _lines(session: AsyncSession, employee_id: UUID) -> int:
  return await count(session, "SELECT count(*) FROM employee_recurring_lines WHERE employee_id = :e", e=employee_id)


class TestCreateRecurringLine:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    assert (await anonymous(app, "POST", f"/salary/employees/{eid}/recurring-lines", json=VALID_LINE)).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await as_viewer(session, company, user)
    assert (await client.post(f"/salary/employees/{eid}/recurring-lines", json=VALID_LINE)).status_code == 403

  async def test_creates_a_recurring_line(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    res = await client.post(f"/salary/employees/{eid}/recurring-lines", json=VALID_LINE)
    assert res.status_code == 201
    data = res.json()["data"]
    assert (data["item_type"], data["amount"]) == ("gross_deduction_other", -670.17)
    assert await _lines(session, eid) == 1

  async def test_returns_404_when_the_employee_is_not_in_the_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(f"/salary/employees/{UNKNOWN}/recurring-lines", json=VALID_LINE)).status_code == 404

  async def test_reports_an_employee_lookup_failure_as_500(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await rename_table(session, "employees")
    assert (await client.post(f"/salary/employees/{eid}/recurring-lines", json=VALID_LINE)).status_code == 500

  async def test_rejects_a_positive_amount_with_a_field_level_400(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    res = await client.post(f"/salary/employees/{eid}/recurring-lines", json={**VALID_LINE, "amount": 670.17})
    assert res.status_code == 400
    assert any(e["field"] == "amount" for e in res.json()["errors"])
    assert await _lines(session, eid) == 0

  async def test_rejects_the_removed_other_addition_type(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    assert (await client.post(f"/salary/employees/{eid}/recurring-lines", json={**VALID_LINE, "item_type": "other", "amount": 500})).status_code == 400

  async def test_rejects_zero_for_every_item_type(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    assert (await client.post(f"/salary/employees/{eid}/recurring-lines", json={**VALID_LINE, "amount": 0})).status_code == 400

  async def test_rejects_valid_to_before_valid_from(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    res = await client.post(f"/salary/employees/{eid}/recurring-lines", json={**VALID_LINE, "valid_from": "2026-06-01", "valid_to": "2026-05-31"})
    assert res.status_code == 400
    assert any(e["field"] == "valid_to" for e in res.json()["errors"])
    assert await _lines(session, eid) == 0

  async def test_accepts_valid_to_equal_to_valid_from(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    res = await client.post(f"/salary/employees/{eid}/recurring-lines", json={**VALID_LINE, "valid_from": "2026-06-01", "valid_to": "2026-06-01"})
    assert res.status_code == 201

  async def test_accepts_an_omitted_valid_to(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    assert (await client.post(f"/salary/employees/{eid}/recurring-lines", json=VALID_LINE)).status_code == 201

  async def test_maps_a_check_violation_from_the_insert_to_400(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await refuse(session, "employee_recurring_lines", when="BEFORE INSERT", message="violates check constraint", errcode="23514")
    assert (await client.post(f"/salary/employees/{eid}/recurring-lines", json=VALID_LINE)).status_code == 400

  async def test_still_reports_a_genuine_db_failure_as_500(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await refuse(session, "employee_recurring_lines", when="BEFORE INSERT", message="connection failure", errcode="08006")
    assert (await client.post(f"/salary/employees/{eid}/recurring-lines", json=VALID_LINE)).status_code == 500

  async def test_a_malformed_id_is_the_route_s_404(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    assert (await client.get("/salary/employees/emp-1/recurring-lines")).status_code == 404
    assert (await client.post("/salary/employees/emp-1/recurring-lines", json=VALID_LINE)).status_code == 404
    assert (await client.patch(f"/salary/employees/{eid}/recurring-lines/nope", json={"amount": -700})).status_code == 404
    assert (await client.delete(f"/salary/employees/{eid}/recurring-lines/nope")).status_code == 404


class TestCreateRecurringTextRow:
  """item_type 'text' (api.salary.text_rows): a standing row of words on every payslip, no amount and no account."""

  TEXT_LINE = {"item_type": "text", "description": "Grundlön 40 000 kr + personligt tillägg 2 000 kr", "valid_from": "2026-01-01"}

  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    assert (await anonymous(app, "POST", f"/salary/employees/{eid}/recurring-lines", json=self.TEXT_LINE)).status_code == 401

  async def test_creates_a_text_row_with_amount_0_no_account_and_the_words_normalised(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await insert_employee(session, company, user.id)
    res = await client.post(
      f"/salary/employees/{eid}/recurring-lines",
      json={**self.TEXT_LINE, "description": " Grundlön 40 000 kr\n + personligt tillägg 2 000 kr ", "account_number": "7210"},
    )
    assert res.status_code == 201
    stored = await row(session, "employee_recurring_lines", res.json()["data"]["id"])
    assert (stored["employee_id"], stored["company_id"], stored["item_type"]) == (eid, company, "text")
    assert (stored["description"], stored["amount"], stored["account_number"]) == (self.TEXT_LINE["description"], 0, None)

  async def test_accepts_an_explicit_0(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    assert (await client.post(f"/salary/employees/{eid}/recurring-lines", json={**self.TEXT_LINE, "amount": 0})).status_code == 201

  @pytest.mark.parametrize("amount", [500, -500])
  async def test_returns_a_field_level_400_for_an_amount_before_any_database_call(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, amount: int
  ) -> None:
    eid = await insert_employee(session, company, user.id)
    await rename_table(session, "employees")
    res = await client.post(f"/salary/employees/{eid}/recurring-lines", json={**self.TEXT_LINE, "amount": amount})
    assert res.status_code == 400
    assert any(e["field"] == "amount" and "textrad har inget belopp" in e["message"] for e in res.json()["errors"])

  async def test_returns_400_for_no_words(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await rename_table(session, "employees")
    res = await client.post(f"/salary/employees/{eid}/recurring-lines", json={**self.TEXT_LINE, "description": " \n "})
    assert res.status_code == 400
    assert res.json()["error"] == "En textrad måste ha en text."

  async def test_returns_400_for_a_deduction_without_an_amount(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await rename_table(session, "employees")
    res = await client.post(
      f"/salary/employees/{eid}/recurring-lines", json={"item_type": "gross_deduction_other", "description": "Bruttolöneavdrag", "valid_from": "2026-01-01"}
    )
    assert res.status_code == 400

  async def test_returns_404_for_an_employee_outside_the_company(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    assert (await client.post(f"/salary/employees/{UNKNOWN}/recurring-lines", json=self.TEXT_LINE)).status_code == 404
    assert await count(session, "SELECT count(*) FROM employee_recurring_lines WHERE company_id = :c", c=company) == 0


class TestPatchRecurringLine:
  async def _setup(self, session: AsyncSession, company: UUID, user: User, **values: Any) -> tuple[UUID, UUID]:
    eid = await insert_employee(session, company, user.id)
    return eid, await line(session, company, user, eid, **values)

  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    eid, lid = await self._setup(session, company, user)
    assert (await anonymous(app, "PATCH", f"/salary/employees/{eid}/recurring-lines/{lid}", json={"amount": -700})).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid, lid = await self._setup(session, company, user)
    await as_viewer(session, company, user)
    assert (await client.patch(f"/salary/employees/{eid}/recurring-lines/{lid}", json={"amount": -700})).status_code == 403

  async def test_updates_the_amount(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid, lid = await self._setup(session, company, user)
    res = await client.patch(f"/salary/employees/{eid}/recurring-lines/{lid}", json={"amount": -700})
    assert res.status_code == 200
    assert res.json()["data"]["amount"] == -700

  async def test_writes_exactly_the_patchable_columns(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid, lid = await self._setup(session, company, user)
    before = await row(session, "employee_recurring_lines", lid)
    res = await client.patch(
      f"/salary/employees/{eid}/recurring-lines/{lid}",
      json={
        "description": "Förmånscykel",
        "amount": -700,
        "account_number": "7399",
        "valid_from": "2026-02-01",
        "valid_to": "2026-12-31",
        "metadata": {"source": "test"},
        "is_active": False,
      },
    )
    assert res.status_code == 200
    after = await row(session, "employee_recurring_lines", lid)
    moved = sorted(k for k in after if k != "updated_at" and after[k] != before[k])
    # description is unchanged in value ('Förmånscykel'), so it is written but does not move.
    assert moved == ["account_number", "amount", "is_active", "metadata", "valid_from", "valid_to"]
    assert after["description"] == "Förmånscykel"

  async def test_returns_404_when_the_line_does_not_exist(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    assert (await client.patch(f"/salary/employees/{eid}/recurring-lines/{UNKNOWN}", json={"amount": -700})).status_code == 404

  async def test_rejects_an_amount_whose_sign_contradicts_the_stored_item_type(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid, lid = await self._setup(session, company, user)
    assert (await client.patch(f"/salary/employees/{eid}/recurring-lines/{lid}", json={"amount": 700})).status_code == 400

  async def test_rejects_a_merged_period_before_the_stored_valid_from(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid, lid = await self._setup(session, company, user, valid_from=date(2026, 6, 1))
    res = await client.patch(f"/salary/employees/{eid}/recurring-lines/{lid}", json={"valid_to": "2026-05-31"})
    assert res.status_code == 400
    assert "Gäller till" in res.json()["error"]

  async def test_maps_a_check_violation_on_the_write_to_400(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid, lid = await self._setup(session, company, user)
    await refuse(session, "employee_recurring_lines", when="BEFORE UPDATE", message="violates check constraint", errcode="23514")
    assert (await client.patch(f"/salary/employees/{eid}/recurring-lines/{lid}", json={"valid_from": "2026-02-01"})).status_code == 400

  async def test_reports_a_transport_failure_on_the_fetch_as_500(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid, lid = await self._setup(session, company, user)
    await rename_table(session, "employee_recurring_lines")
    assert (await client.patch(f"/salary/employees/{eid}/recurring-lines/{lid}", json={"amount": -700})).status_code == 500


class TestDeleteRecurringLine:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    lid = await line(session, company, user, eid)
    assert (await anonymous(app, "DELETE", f"/salary/employees/{eid}/recurring-lines/{lid}")).status_code == 401

  async def test_hard_deletes_a_line_never_derived_into_a_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    lid = await line(session, company, user, eid)
    res = await client.delete(f"/salary/employees/{eid}/recurring-lines/{lid}")
    assert res.status_code == 200
    assert res.json()["data"]["deleted"] is True
    assert await _lines(session, eid) == 0

  async def test_returns_404_when_the_delete_matches_no_row(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    assert (await client.delete(f"/salary/employees/{eid}/recurring-lines/{UNKNOWN}")).status_code == 404

  async def test_deactivates_instead_of_deleting_when_derived_rows_reference_the_line(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await insert_employee(session, company, user.id)
    lid = await line(session, company, user, eid)
    run_id = await insert_run(session, company, user.id)
    sre = await insert_run_employee(session, company, run_id, eid)
    await insert_line_item(session, company, sre, item_type="gross_deduction_other", amount=-670.17, source_recurring_line_id=lid)
    res = await client.delete(f"/salary/employees/{eid}/recurring-lines/{lid}")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["deleted"] is False
    assert data["deactivated"] is True
    assert (await row(session, "employee_recurring_lines", lid))["is_active"] is False
