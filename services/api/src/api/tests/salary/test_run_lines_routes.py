"""Ports of src/app/api/salary/runs/[id]/lines/__tests__/route.test.ts (18 cases),
lines/[lineId]/__tests__/route.test.ts (14 cases) and lines/[lineId]/__tests__/sparse-patch.test.ts (9 cases).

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
    assert (stored["salary_run_employee_id"], stored["item_type"], stored["account_number"]) == (sre, "bonus", None)

  async def test_stores_the_flags_of_the_type_whatever_the_body_says(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    body = {**self._body(sre), "item_type": "benefit_meals", "description": "Kostförmån", "amount": 500, "is_avgift_basis": False}
    res = await client.post(f"/salary/runs/{run_id}/lines", json=body)
    assert res.status_code == 201
    stored = await row(session, "salary_line_items", res.json()["data"]["id"])
    assert (stored["is_taxable"], stored["is_avgift_basis"], stored["is_vacation_basis"]) == (True, True, False)


FLAGS = ("is_taxable", "is_avgift_basis", "is_vacation_basis", "is_gross_deduction", "is_net_deduction")
UNKNOWN = "00000000-0000-4000-8000-000000000001"


async def _post(client: httpx.AsyncClient, run_id: Any, body: dict[str, Any]) -> httpx.Response:
  return await client.post(f"/salary/runs/{run_id}/lines", json=body)


async def _lines(session: AsyncSession, sre: UUID) -> int:
  return await count(session, "SELECT count(*) FROM salary_line_items WHERE salary_run_employee_id = :s", s=sre)


class TestCreateTextAndZeroRows:
  """Text rows and the 0 kr rule every door shares (crm#1076)."""

  def _body(self, sre: UUID, **extra: Any) -> dict[str, Any]:
    return {"salary_run_employee_id": str(sre), "item_type": "text", "description": "Lön enligt kollektivavtal", **extra}

  def _bonus(self, sre: UUID, **extra: Any) -> dict[str, Any]:
    return {"salary_run_employee_id": str(sre), "item_type": "bonus", "description": "Bonus", "amount": 5000, **extra}

  async def test_returns_401_for_a_text_row_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    assert (await anonymous(app, "POST", f"/salary/runs/{run_id}/lines", json=self._body(sre))).status_code == 401

  async def test_creates_a_text_row_with_words_only(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    res = await _post(client, run_id, self._body(sre, description="  Lön enligt\n  kollektivavtal  ", account_number="7210"))
    assert res.status_code == 201
    stored = await row(session, "salary_line_items", res.json()["data"]["id"])
    assert (stored["salary_run_employee_id"], stored["company_id"], stored["item_type"]) == (sre, company, "text")
    assert stored["description"] == "Lön enligt kollektivavtal"
    assert (stored["quantity"], stored["unit_price"], stored["amount"], stored["account_number"]) == (None, None, 0, None)
    assert [stored[f] for f in FLAGS] == [False] * 5

  async def test_accepts_an_explicit_0_kr_amount_on_a_text_row(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    assert (await _post(client, run_id, self._body(sre, amount=0))).status_code == 201

  async def test_returns_400_for_a_text_row_with_an_amount(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    res = await _post(client, run_id, self._body(sre, amount=500))
    assert res.status_code == 400
    assert res.json() == {"error": "En textrad har inget belopp. Lägg beloppet på en egen rad.", "code": "VALIDATION_ERROR"}
    assert await _lines(session, sre) == 0

  async def test_returns_400_for_a_text_row_with_a_quantity_or_no_words(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    for extra, message in (
      ({"quantity": 2}, "En textrad har inget antal eller á-pris."),
      ({"description": "  \n "}, "En textrad måste ha en text."),
    ):
      res = await _post(client, run_id, self._body(sre, **extra))
      assert (res.status_code, res.json()["error"]) == (400, message)

  async def test_returns_400_for_a_0_kr_money_row_and_one_without_an_amount(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    without = self._bonus(sre)
    del without["amount"]
    for body in (self._bonus(sre, amount=0), self._bonus(sre, amount=0.004), without):
      res = await _post(client, run_id, body)
      assert (res.status_code, res.json()["code"]) == (400, "VALIDATION_ERROR")
      assert "inte är 0 kr" in res.json()["error"]
    assert await _lines(session, sre) == 0

  async def test_returns_400_for_a_wrong_sign(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    for item_type, amount in (("gross_deduction_other", 1000), ("mileage_taxfree", -300), ("benefit_other", -100)):
      res = await _post(client, run_id, self._bonus(sre, item_type=item_type, amount=amount))
      assert (res.status_code, res.json()["code"]) == (400, "VALIDATION_ERROR"), item_type
    assert await _lines(session, sre) == 0

  async def test_returns_404_for_an_unknown_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    _, sre = await run_with_employee(session, company, user)
    res = await _post(client, UNKNOWN, self._body(sre))
    assert (res.status_code, res.json()["code"]) == (404, "SALARY_RUN_NOT_FOUND")

  async def test_returns_404_for_an_employee_who_is_not_on_the_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, _ = await run_with_employee(session, company, user)
    res = await _post(client, run_id, self._body(UUID(UNKNOWN)))
    assert (res.status_code, res.json()["code"]) == (404, "SALARY_RUN_EMPLOYEE_NOT_FOUND")


class TestCreateVacationRows:
  """Vacation days taken: the days alone are enough (crm#1331)."""

  def _body(self, sre: Any, **extra: Any) -> dict[str, Any]:
    return {"salary_run_employee_id": str(sre), "item_type": "vacation", "description": "Semester", "quantity": 5, **extra}

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    assert (await anonymous(app, "POST", f"/salary/runs/{run_id}/lines", json=self._body(sre))).status_code == 401

  async def test_creates_a_vacation_row_with_days_and_no_amount(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    res = await _post(client, run_id, self._body(sre, vacation_category="saved"))
    assert res.status_code == 201
    stored = await row(session, "salary_line_items", res.json()["data"]["id"])
    assert (stored["item_type"], stored["quantity"], stored["amount"], stored["vacation_category"]) == ("vacation", 5, 0, "saved")

  async def test_keeps_the_explicit_0_kr_workaround_and_a_semestertillagg_amount(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    for amount in (0, 860):
      res = await _post(client, run_id, self._body(sre, amount=amount))
      assert res.status_code == 201
      stored = await row(session, "salary_line_items", res.json()["data"]["id"])
      assert (stored["quantity"], stored["amount"]) == (5, amount)

  async def test_returns_400_with_the_swedish_reason_for_neither_days_nor_an_amount(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id, sre = await run_with_employee(session, company, user)
    body = self._body(sre)
    del body["quantity"]
    res = await _post(client, run_id, body)
    assert (res.status_code, res.json()["code"]) == (400, "VALIDATION_ERROR")
    assert "semesterrad behöver antal semesterdagar" in res.json()["error"]
    assert await _lines(session, sre) == 0

  async def test_returns_404_for_an_unknown_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    _, sre = await run_with_employee(session, company, user)
    res = await _post(client, UNKNOWN, self._body(sre))
    assert (res.status_code, res.json()["code"]) == (404, "SALARY_RUN_NOT_FOUND")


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

  async def test_has_nothing_to_update_in_a_patch_of_flags(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, lid = await line_in_run(session, company, user)
    assert (await client.patch(f"/salary/runs/{run_id}/lines/{lid}", json={"is_avgift_basis": False})).status_code == 400

  async def test_answers_404_for_ids_that_are_not_uuids(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    """No TS case: the uuid guard in front of both verbs."""
    run_id, lid = await line_in_run(session, company, user)
    for method in ("PATCH", "DELETE"):
      for url, code in ((f"/salary/runs/new/lines/{lid}", "SALARY_RUN_NOT_FOUND"), (f"/salary/runs/{run_id}/lines/new", "SALARY_LINE_NOT_FOUND")):
        res = await client.request(method, url, json={"amount": 100})
        assert (res.status_code, res.json()["error"]["code"]) == (404, code)


class TestPatchTextAndZeroRows:
  """Text rows and the 0 kr rule every door shares (crm#1076)."""

  async def _text_line(self, session: AsyncSession, company: UUID, user: User) -> tuple[UUID, UUID]:
    run_id, sre = await run_with_employee(session, company, user)
    flags = dict.fromkeys(FLAGS, False)
    return run_id, await insert_line_item(session, company, sre, item_type="text", description="Lön enligt kollektivavtal", amount=0, sort_order=5, **flags)

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, lid = await self._text_line(session, company, user)
    assert (await anonymous(app, "PATCH", f"/salary/runs/{run_id}/lines/{lid}", json={"description": "Ny text"})).status_code == 401

  async def test_updates_the_words_of_a_text_row_and_keeps_it_words_only(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id, lid = await self._text_line(session, company, user)
    body = {"description": " Ny text\n på två rader ", "is_taxable": True, "account_number": "7210"}
    res = await client.patch(f"/salary/runs/{run_id}/lines/{lid}", json=body)
    assert (res.status_code, res.json()["data"]["id"]) == (200, str(lid))
    stored = await row(session, "salary_line_items", lid)
    assert (stored["description"], stored["account_number"]) == ("Ny text på två rader", None)
    assert [stored[f] for f in FLAGS] == [False] * 5

  async def test_returns_400_for_an_amount_on_a_text_row(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, lid = await self._text_line(session, company, user)
    res = await client.patch(f"/salary/runs/{run_id}/lines/{lid}", json={"amount": 250})
    assert res.status_code == 400
    assert res.json() == {"error": "En textrad har inget belopp. Lägg beloppet på en egen rad.", "code": "VALIDATION_ERROR"}
    assert (await row(session, "salary_line_items", lid))["amount"] == 0

  async def test_returns_400_when_a_money_row_is_patched_to_0_kr(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, lid = await line_in_run(session, company, user)
    res = await client.patch(f"/salary/runs/{run_id}/lines/{lid}", json={"amount": 0})
    assert (res.status_code, res.json()["code"]) == (400, "VALIDATION_ERROR")
    assert "inte är 0 kr" in res.json()["error"]
    assert (await row(session, "salary_line_items", lid))["amount"] == 50

  async def test_returns_400_when_a_row_is_turned_into_or_out_of_a_text_row(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id, text_id = await self._text_line(session, company, user)
    sre = (await row(session, "salary_line_items", text_id))["salary_run_employee_id"]
    bonus_id = await insert_line_item(session, company, sre, item_type="bonus", amount=5000)
    for lid, item_type in ((bonus_id, "text"), (text_id, "bonus")):
      res = await client.patch(f"/salary/runs/{run_id}/lines/{lid}", json={"item_type": item_type})
      assert res.status_code == 400
      assert "kan inte göras om till eller från en textrad" in res.json()["error"]

  async def test_returns_404_for_an_unknown_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    _, lid = await self._text_line(session, company, user)
    res = await client.patch(f"/salary/runs/{UNKNOWN}/lines/{lid}", json={"description": "Ny text"})
    assert (res.status_code, res.json()["code"]) == (404, "SALARY_RUN_NOT_FOUND")

  async def test_returns_404_for_a_text_row_of_another_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    _, lid = await self._text_line(session, company, user)
    other = await insert_run(session, company, user.id, period_month=8)
    res = await client.patch(f"/salary/runs/{other}/lines/{lid}", json={"description": "Ny text"})
    assert (res.status_code, res.json()["code"]) == (404, "SALARY_LINE_NOT_FOUND")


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
    return await client.patch(f"/salary/runs/{UNKNOWN}/lines/{UNKNOWN}", json=body)

  async def test_sends_only_the_named_field(self, client: httpx.AsyncClient, company: UUID, calls: list) -> None:
    assert (await self._patch(client, {"amount": 5500})).status_code == 200
    assert calls[0]["patch"] == {"amount": 5500}

  async def test_does_not_resurrect_the_default_flags(self, client: httpx.AsyncClient, company: UUID, calls: list) -> None:
    await self._patch(client, {"amount": 5500})
    for flag in ("is_taxable", "is_avgift_basis", "is_vacation_basis", "is_gross_deduction", "is_net_deduction", "sort_order"):
      assert flag not in calls[0]["patch"]

  async def test_still_writes_a_defaulted_field_set_explicitly(self, client: httpx.AsyncClient, company: UUID, calls: list) -> None:
    await self._patch(client, {"amount": 5500, "sort_order": 3})
    assert calls[0]["patch"] == {"amount": 5500, "sort_order": 3}

  async def test_drops_flags_from_a_patch(self, client: httpx.AsyncClient, company: UUID, calls: list) -> None:
    await self._patch(client, {"amount": 5500, "is_net_deduction": True})
    assert calls[0]["patch"] == {"amount": 5500}

  async def test_rejects_null_on_a_non_nullable_field(self, client: httpx.AsyncClient, company: UUID, calls: list) -> None:
    assert (await self._patch(client, {"amount": None})).status_code == 400
    assert calls == []

  async def test_forwards_account_number_null(self, client: httpx.AsyncClient, company: UUID, calls: list) -> None:
    assert (await self._patch(client, {"account_number": None})).status_code == 200
    assert calls[0]["patch"] == {"account_number": None}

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
