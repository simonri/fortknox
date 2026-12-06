"""Ports of src/app/api/salary/runs/[id]/lines/__tests__/route.test.ts (3 cases),
lines/[lineId]/__tests__/route.test.ts (6 cases) and lines/[lineId]/__tests__/sparse-patch.test.ts (7 cases).

The sparse-patch cases mocked updatePayslipLine and inspected the patch it received; here it is replaced the same
way (the route module's reference to the lib), as the TS did.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.salary import payslip_lines
from api.tests.port_manifest import behind_pin
from api.tests.salary.conftest import anonymous, as_viewer, count, insert_employee, insert_line_item, insert_run, insert_run_employee, row
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def run_with_employee(session: AsyncSession, company: UUID, user: User) -> tuple[UUID, UUID]:
  run_id = await insert_run(session, company, user.id)
  eid = await insert_employee(session, company, user.id)
  return run_id, await insert_run_employee(session, company, run_id, eid)


class TestCreateLine:
  def _body(self, sre: UUID) -> dict[str, Any]:
    return {"salary_run_employee_id": str(sre), "item_type": "bonus", "description": "Bonus", "amount": 5000}

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    assert (await anonymous(app, "POST", f"/salary/runs/{run_id}/lines", json=self._body(sre))).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    await as_viewer(session, company, user)
    assert (await client.post(f"/salary/runs/{run_id}/lines", json=self._body(sre))).status_code == 403

  async def test_creates_a_line_item_on_a_draft_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    res = await client.post(f"/salary/runs/{run_id}/lines", json=self._body(sre))
    assert res.status_code == 201
    data = res.json()["data"]
    stored = await row(session, "salary_line_items", data["id"])
    assert (stored["salary_run_employee_id"], stored["item_type"], stored["account_number"]) == (sre, "bonus", "7210")


async def line_in_run(session: AsyncSession, company: UUID, user: User) -> tuple[UUID, UUID]:
  run_id, sre = await run_with_employee(session, company, user)
  return run_id, await insert_line_item(session, company, sre, item_type="bonus", amount=50)


class TestPatchLine:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, lid = await line_in_run(session, company, user)
    assert (await anonymous(app, "PATCH", f"/salary/runs/{run_id}/lines/{lid}", json={"amount": 100})).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, lid = await line_in_run(session, company, user)
    await as_viewer(session, company, user)
    assert (await client.patch(f"/salary/runs/{run_id}/lines/{lid}", json={"amount": 100})).status_code == 403

  async def test_updates_a_line_on_a_draft_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, lid = await line_in_run(session, company, user)
    res = await client.patch(f"/salary/runs/{run_id}/lines/{lid}", json={"amount": 100})
    assert res.status_code == 200
    assert res.json()["data"]["id"] == str(lid)
    assert float((await row(session, "salary_line_items", lid))["amount"]) == 100


class TestDeleteLine:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, lid = await line_in_run(session, company, user)
    assert (await anonymous(app, "DELETE", f"/salary/runs/{run_id}/lines/{lid}")).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, lid = await line_in_run(session, company, user)
    await as_viewer(session, company, user)
    assert (await client.delete(f"/salary/runs/{run_id}/lines/{lid}")).status_code == 403

  async def test_deletes_a_line_on_a_draft_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, lid = await line_in_run(session, company, user)
    res = await client.delete(f"/salary/runs/{run_id}/lines/{lid}")
    assert res.status_code == 200
    assert res.json()["data"]["deleted"] is True
    assert await count(session, "SELECT count(*) FROM salary_line_items WHERE id = :id", id=lid) == 0


class TestSparsePatch:
  @pytest.fixture
  def calls(self, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    recorded: list[dict[str, Any]] = []

    async def fake_update(session: Any, **kwargs: Any) -> dict[str, Any]:
      recorded.append(kwargs)
      return {"ok": True, "data": {"id": "line-1"}}

    monkeypatch.setattr(payslip_lines, "update_payslip_line", fake_update)
    return recorded

  async def _patch(self, client: httpx.AsyncClient, body: Any) -> httpx.Response:
    return await client.patch("/salary/runs/run-1/lines/line-1", json=body)

  async def test_sends_only_the_named_field(self, client: httpx.AsyncClient, company: UUID, calls: list) -> None:
    assert (await self._patch(client, {"amount": 5500})).status_code == 200
    assert calls[0]["patch"] == {"amount": 5500}

  async def test_does_not_resurrect_the_default_flags(self, client: httpx.AsyncClient, company: UUID, calls: list) -> None:
    await self._patch(client, {"amount": 5500})
    for flag in ("is_taxable", "is_avgift_basis", "is_vacation_basis", "is_gross_deduction", "is_net_deduction", "sort_order"):
      assert flag not in calls[0]["patch"]

  @behind_pin("files", "src/app/api/salary/runs/[id]/lines/[lineId]/__tests__/sparse-patch.test.ts", "the line flags leave the request at the pin")
  async def test_still_writes_a_default_carrying_flag_set_explicitly(self, client: httpx.AsyncClient, company: UUID, calls: list) -> None:
    await self._patch(client, {"is_net_deduction": True})
    assert calls[0]["patch"] == {"is_net_deduction": True}

  @behind_pin("files", "src/app/api/salary/runs/[id]/lines/[lineId]/__tests__/sparse-patch.test.ts", "account_number null drops an override at the pin")
  async def test_rejects_null_on_a_non_nullable_field(self, client: httpx.AsyncClient, company: UUID, calls: list) -> None:
    assert (await self._patch(client, {"account_number": None})).status_code == 400
    assert calls == []

  async def test_drops_unknown_keys(self, client: httpx.AsyncClient, company: UUID, calls: list) -> None:
    await self._patch(client, {"amount": 100, "company_id": "other-company", "id": "other-line"})
    assert calls[0]["patch"] == {"amount": 100}

  async def test_returns_400_for_an_empty_body(self, client: httpx.AsyncClient, company: UUID, calls: list) -> None:
    res = await self._patch(client, {})
    assert res.status_code == 400
    assert res.json()["error"] == "Inget att uppdatera"
    assert calls == []

  async def test_still_rejects_an_invalid_value(self, client: httpx.AsyncClient, company: UUID, calls: list) -> None:
    assert (await self._patch(client, {"amount": "inte ett tal"})).status_code == 400
    assert calls == []


class TestOneOffTaxLines:
  """Fix-round cases (no TS counterpart): a parsed body carries the amount as a Decimal (ZMoney); the TS validator's
  `line.amount > 0` accepts it, and updatePayslipLine's roundOre runs on it."""

  async def test_creates_a_bonus_line_with_one_off_tax(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    body = {"salary_run_employee_id": str(sre), "item_type": "bonus", "description": "Bonus", "amount": 5000.005, "one_off_tax_percent": 30}
    res = await client.post(f"/salary/runs/{run_id}/lines", json=body)
    assert res.status_code == 201, res.text
    stored = await row(session, "salary_line_items", res.json()["data"]["id"])
    assert (stored["amount"], stored["one_off_tax_percent"]) == (Decimal("5000.01"), 30)

  async def test_refuses_one_off_tax_on_a_non_positive_amount(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    body = {"salary_run_employee_id": str(sre), "item_type": "bonus", "description": "Bonus", "amount": -100, "one_off_tax_percent": 30}
    res = await client.post(f"/salary/runs/{run_id}/lines", json=body)
    assert res.status_code == 400
    assert await count(session, "SELECT count(*) FROM salary_line_items WHERE salary_run_employee_id = :s", s=sre) == 0

  async def test_patches_the_amount_of_a_line_with_one_off_tax(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    lid = await insert_line_item(session, company, sre, item_type="bonus", amount=1000, one_off_tax_percent=30)
    res = await client.patch(f"/salary/runs/{run_id}/lines/{lid}", json={"amount": 2500.5})
    assert res.status_code == 200, res.text
    assert (await row(session, "salary_line_items", lid))["amount"] == Decimal("2500.50")

  async def test_patches_another_field_of_a_line_with_one_off_tax(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    lid = await insert_line_item(session, company, sre, item_type="bonus", amount=1000, one_off_tax_percent=30)
    res = await client.patch(f"/salary/runs/{run_id}/lines/{lid}", json={"item_type": "commission"})
    assert res.status_code == 200, res.text
    assert (await row(session, "salary_line_items", lid))["item_type"] == "commission"

  async def test_patch_rounds_a_negative_half_ore_as_round_ore(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    lid = await insert_line_item(session, company, sre, item_type="correction", amount=50)
    res = await client.patch(f"/salary/runs/{run_id}/lines/{lid}", json={"amount": -1.005})
    assert res.status_code == 200, res.text
    # roundOre(-1.005) is -1 (Math.round's halves go toward +Infinity); Postgres' numeric cast would give -1.01.
    assert (await row(session, "salary_line_items", lid))["amount"] == Decimal("-1.00")
