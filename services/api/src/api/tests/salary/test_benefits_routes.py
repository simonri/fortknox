"""Ports of src/app/api/salary/employees/[id]/benefits/__tests__/route.test.ts (12 cases) and
benefits/[benefitId]/__tests__/route.test.ts (22 cases).

Queued Supabase answers become rows; a queued insert/update/delete error is a trigger raising that SQLSTATE, a failed
read is the table renamed away (42P01), and "the row disappears between fetch and update" is a trigger that skips
the update. "Nothing was attempted against the DB" is read as "nothing was written".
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
  skip_writes,
)
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

VALID_BENEFIT = {"benefit_type": "other", "description": "Friskvård", "monthly_value": 500, "valid_from": "2026-01-01"}
UNKNOWN = "00000000-0000-4000-8000-000000000001"


async def benefit(session: AsyncSession, company: UUID, user: User, employee_id: UUID, **values: Any) -> UUID:
  return await insert_row(
    session,
    "employee_benefits",
    {
      "employee_id": employee_id,
      "company_id": company,
      "user_id": user.id,
      "benefit_type": "other",
      "description": "Friskvård",
      "monthly_value": 500,
      "valid_from": date(2026, 6, 1),
      "valid_to": date(2026, 12, 31),
      **values,
    },
  )


async def _benefit_count(session: AsyncSession, employee_id: UUID) -> int:
  return await count(session, "SELECT count(*) FROM employee_benefits WHERE employee_id = :e", e=employee_id)


class TestListBenefits:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    assert (await anonymous(app, "GET", f"/salary/employees/{eid}/benefits")).status_code == 401

  async def test_returns_404_when_the_employee_is_not_in_the_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get(f"/salary/employees/{UNKNOWN}/benefits")
    assert res.status_code == 404
    assert res.json()["error"] == "Anställd hittades inte"

  async def test_lists_active_benefits_only(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    active = await benefit(session, company, user, eid)
    await benefit(session, company, user, eid, is_active=False)
    other_emp = await insert_employee(session, company, user.id, personnummer="190101010000")
    await benefit(session, company, user, other_emp)
    res = await client.get(f"/salary/employees/{eid}/benefits")
    assert res.status_code == 200
    assert [(b["id"], b["is_active"]) for b in res.json()["data"]] == [(str(active), True)]


class TestCreateBenefit:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    assert (await anonymous(app, "POST", f"/salary/employees/{eid}/benefits", json=VALID_BENEFIT)).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await as_viewer(session, company, user)
    assert (await client.post(f"/salary/employees/{eid}/benefits", json=VALID_BENEFIT)).status_code == 403

  async def test_creates_a_benefit(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    res = await client.post(f"/salary/employees/{eid}/benefits", json=VALID_BENEFIT)
    assert res.status_code == 201
    data = res.json()["data"]
    assert (data["benefit_type"], data["monthly_value"]) == ("other", 500)
    assert (await row(session, "employee_benefits", data["id"]))["employee_id"] == eid

  async def test_returns_404_when_the_employee_is_not_in_the_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(f"/salary/employees/{UNKNOWN}/benefits", json=VALID_BENEFIT)).status_code == 404

  async def test_rejects_valid_to_before_valid_from_with_an_actionable_400(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await insert_employee(session, company, user.id)
    res = await client.post(f"/salary/employees/{eid}/benefits", json={**VALID_BENEFIT, "valid_from": "2026-06-01", "valid_to": "2026-05-31"})
    assert res.status_code == 400
    body = res.json()
    assert any(e["field"] == "valid_to" for e in body["errors"])
    assert "Gäller till" in body["error"]
    assert "Gäller från" in body["error"]
    assert "löpande" in body["error"]
    assert await _benefit_count(session, eid) == 0

  async def test_accepts_valid_to_equal_to_valid_from(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    res = await client.post(f"/salary/employees/{eid}/benefits", json={**VALID_BENEFIT, "valid_from": "2026-06-01", "valid_to": "2026-06-01"})
    assert res.status_code == 201

  async def test_accepts_an_omitted_valid_to(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    assert (await client.post(f"/salary/employees/{eid}/benefits", json=VALID_BENEFIT)).status_code == 201

  async def test_maps_a_check_violation_from_the_insert_to_400(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await refuse(session, "employee_benefits", when="BEFORE INSERT", message="violates check constraint", errcode="23514")
    assert (await client.post(f"/salary/employees/{eid}/benefits", json=VALID_BENEFIT)).status_code == 400

  async def test_still_reports_a_genuine_db_failure_as_500(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    await refuse(session, "employee_benefits", when="BEFORE INSERT", message="connection failure", errcode="08006")
    assert (await client.post(f"/salary/employees/{eid}/benefits", json=VALID_BENEFIT)).status_code == 500


class TestDeleteBenefit:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    bid = await benefit(session, company, user, eid)
    assert (await anonymous(app, "DELETE", f"/salary/employees/{eid}/benefits/{bid}")).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    bid = await benefit(session, company, user, eid)
    await as_viewer(session, company, user)
    assert (await client.delete(f"/salary/employees/{eid}/benefits/{bid}")).status_code == 403

  async def test_hard_deletes_a_benefit_no_payslip_line_derives_from(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    bid = await benefit(session, company, user, eid)
    res = await client.delete(f"/salary/employees/{eid}/benefits/{bid}")
    assert res.status_code == 200
    assert res.json()["data"] == {"id": str(bid), "deleted": True, "deactivated": False}
    assert await _benefit_count(session, eid) == 0

  async def _derived(self, session: AsyncSession, company: UUID, user: User, eid: UUID, bid: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    sre = await insert_run_employee(session, company, run_id, eid)
    await insert_line_item(session, company, sre, item_type="benefit_other", source_benefit_id=bid)

  async def test_keeps_and_deactivates_a_benefit_a_payslip_line_derives_from(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await insert_employee(session, company, user.id)
    bid = await benefit(session, company, user, eid)
    await self._derived(session, company, user, eid, bid)
    res = await client.delete(f"/salary/employees/{eid}/benefits/{bid}")
    assert res.status_code == 200
    assert res.json()["data"] == {"id": str(bid), "deleted": False, "deactivated": True}
    assert (await row(session, "employee_benefits", bid))["is_active"] is False

  async def test_keeps_and_deactivates_when_the_foreign_key_refuses_the_delete(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await insert_employee(session, company, user.id)
    bid = await benefit(session, company, user, eid)
    await refuse(
      session, "employee_benefits", when="BEFORE DELETE", message='violates foreign key constraint "salary_line_items_source_benefit_id_fkey"', errcode="23503"
    )
    res = await client.delete(f"/salary/employees/{eid}/benefits/{bid}")
    assert res.status_code == 200
    assert res.json()["data"] == {"id": str(bid), "deleted": False, "deactivated": True}
    assert (await row(session, "employee_benefits", bid))["is_active"] is False

  async def test_returns_404_when_no_benefit_matched(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    res = await client.delete(f"/salary/employees/{eid}/benefits/{UNKNOWN}")
    assert res.status_code == 404
    assert res.json()["error"] == "Förmån hittades inte"

  async def test_maps_a_failure_on_the_referencing_line_count_to_500(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    bid = await benefit(session, company, user, eid)
    await rename_table(session, "salary_line_items")
    res = await client.delete(f"/salary/employees/{eid}/benefits/{bid}")
    assert res.status_code == 500
    stored = await row(session, "employee_benefits", bid)
    assert stored["is_active"] is True


STORED = {"benefit_type": "other", "valid_from": date(2026, 6, 1), "valid_to": date(2026, 12, 31)}


class TestPatchBenefit:
  async def _setup(self, session: AsyncSession, company: UUID, user: User, **values: Any) -> tuple[UUID, UUID]:
    eid = await insert_employee(session, company, user.id)
    return eid, await benefit(session, company, user, eid, **{**STORED, **values})

  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    eid, bid = await self._setup(session, company, user)
    assert (await anonymous(app, "PATCH", f"/salary/employees/{eid}/benefits/{bid}", json={"monthly_value": 100})).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid, bid = await self._setup(session, company, user)
    await as_viewer(session, company, user)
    assert (await client.patch(f"/salary/employees/{eid}/benefits/{bid}", json={"monthly_value": 100})).status_code == 403

  async def test_updates_the_benefit(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid, bid = await self._setup(session, company, user)
    res = await client.patch(f"/salary/employees/{eid}/benefits/{bid}", json={"monthly_value": 100})
    assert res.status_code == 200
    assert res.json()["data"]["id"] == str(bid)
    assert res.json()["data"]["monthly_value"] == 100

  async def test_returns_404_when_the_benefit_does_not_exist(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id)
    res = await client.patch(f"/salary/employees/{eid}/benefits/{UNKNOWN}", json={"monthly_value": 100})
    assert res.status_code == 404
    assert res.json()["error"] == "Förmån hittades inte"

  async def test_rejects_both_dates_in_body_with_valid_to_before_valid_from(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid, bid = await self._setup(session, company, user)
    res = await client.patch(f"/salary/employees/{eid}/benefits/{bid}", json={"valid_from": "2026-06-01", "valid_to": "2026-05-31"})
    assert res.status_code == 400
    assert any(e["field"] == "valid_to" for e in res.json()["errors"])
    assert "Gäller till" in res.json()["error"]

  async def test_rejects_a_valid_to_only_patch_before_the_stored_valid_from(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid, bid = await self._setup(session, company, user)
    res = await client.patch(f"/salary/employees/{eid}/benefits/{bid}", json={"valid_to": "2026-05-31"})
    assert res.status_code == 400
    assert "Gäller till" in res.json()["error"]
    assert "hittades inte" not in res.json()["error"]
    assert (await row(session, "employee_benefits", bid))["valid_to"] == date(2026, 12, 31)

  async def test_rejects_a_valid_from_only_patch_after_the_stored_valid_to(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid, bid = await self._setup(session, company, user)
    res = await client.patch(f"/salary/employees/{eid}/benefits/{bid}", json={"valid_from": "2027-01-01"})
    assert res.status_code == 400
    assert (await row(session, "employee_benefits", bid))["valid_from"] == date(2026, 6, 1)

  async def test_accepts_a_valid_to_only_patch_on_the_stored_valid_from(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid, bid = await self._setup(session, company, user)
    assert (await client.patch(f"/salary/employees/{eid}/benefits/{bid}", json={"valid_to": "2026-06-01"})).status_code == 200

  async def test_accepts_both_dates_equal(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid, bid = await self._setup(session, company, user)
    res = await client.patch(f"/salary/employees/{eid}/benefits/{bid}", json={"valid_from": "2026-06-01", "valid_to": "2026-06-01"})
    assert res.status_code == 200

  async def test_accepts_valid_to_null(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid, bid = await self._setup(session, company, user)
    res = await client.patch(f"/salary/employees/{eid}/benefits/{bid}", json={"valid_to": None})
    assert res.status_code == 200
    assert res.json()["data"]["valid_to"] is None

  async def test_accepts_a_valid_from_only_patch_when_the_stored_valid_to_is_null(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid, bid = await self._setup(session, company, user, valid_to=None)
    assert (await client.patch(f"/salary/employees/{eid}/benefits/{bid}", json={"valid_from": "2030-01-01"})).status_code == 200

  async def test_maps_a_check_violation_on_the_update_to_400_with_the_period_message(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid, bid = await self._setup(session, company, user)
    await refuse(session, "employee_benefits", when="BEFORE UPDATE", message='violates check constraint "employee_benefits_check"', errcode="23514")
    res = await client.patch(f"/salary/employees/{eid}/benefits/{bid}", json={"monthly_value": 100})
    assert res.status_code == 400
    assert "Gäller till" in res.json()["error"]
    assert "hittades inte" not in res.json()["error"]

  async def test_maps_a_real_db_failure_on_the_update_to_500(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid, bid = await self._setup(session, company, user)
    await refuse(session, "employee_benefits", when="BEFORE UPDATE", message="connection failure", errcode="08006")
    res = await client.patch(f"/salary/employees/{eid}/benefits/{bid}", json={"monthly_value": 100})
    assert res.status_code == 500
    assert "hittades inte" not in res.json()["error"]

  async def test_keeps_404_when_the_row_disappears_between_fetch_and_update(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid, bid = await self._setup(session, company, user)
    await skip_writes(session, "employee_benefits")
    res = await client.patch(f"/salary/employees/{eid}/benefits/{bid}", json={"monthly_value": 100})
    assert res.status_code == 404
    assert res.json()["error"] == "Förmån hittades inte"

  async def test_maps_a_failed_existence_lookup_to_500(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid, bid = await self._setup(session, company, user)
    await rename_table(session, "employee_benefits")
    res = await client.patch(f"/salary/employees/{eid}/benefits/{bid}", json={"monthly_value": 100})
    assert res.status_code == 500
    assert "hittades inte" not in res.json()["error"]


@pytest.mark.asyncio
async def test_a_malformed_id_answers_404_before_the_database_reads_it(client: httpx.AsyncClient, company: UUID) -> None:
  """withRouteContext's uuidParams (at f55bc8614 on the employee and benefit routes): no 22P02 reaches the client."""
  for method, path in (
    ("GET", "/salary/employees/x"),
    ("DELETE", "/salary/employees/x"),
    ("GET", "/salary/employees/x/benefits"),
    ("DELETE", "/salary/employees/x/benefits/y"),
  ):
    assert (await client.request(method, path)).status_code == 404, path
