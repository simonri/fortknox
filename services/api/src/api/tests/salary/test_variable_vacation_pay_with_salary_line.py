"""Port of src/lib/salary/__tests__/variable-vacation-pay-with-salary-line.test.ts (12 cases): a payslip row of
semesterlön for rörliga lönedelar paid with the salary under a central kollektivavtal (Semesterlagen 2 a § andra stycket,
api.salary.variable_vacation_pay). The line command accepts the mark only on a positive semesterersättning row of an
employee on sammalöneregeln, records the confirmation in audit_log before the row is written (and writes nothing when it
cannot), and keeps the row semesterersättning on an edit.

The TS cases of a database without the column (before its migration) are the unmarked row here."""

import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
import pytest_asyncio
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.common.api_schemas.salary import UpdateSalaryLineItemSchema
from api.salary.payslip_lines import (
  VARIABLE_VACATION_PAY_WITH_SALARY_AMOUNT_MESSAGE,
  VARIABLE_VACATION_PAY_WITH_SALARY_RECORD_MESSAGE,
  VARIABLE_VACATION_PAY_WITH_SALARY_RETYPE_MESSAGE,
  VARIABLE_VACATION_PAY_WITH_SALARY_RULE_MESSAGE,
  VARIABLE_VACATION_PAY_WITH_SALARY_TYPE_MESSAGE,
)
from api.salary.sammaloneregeln_kollektivavtal_record import VARIABLE_VACATION_PAY_WITH_SALARY_GUARD
from api.tests.salary.conftest import refuse, row
from api.tests.salary.test_payslip_lines import World, world
from sqlalchemy import text

__all__ = ["world"]

pytestmark = pytest.mark.asyncio

PAID_WITH_SALARY: dict[str, Any] = {
  "item_type": "semesterersattning",
  "description": "Semesterlön rörliga lönedelar",
  "amount": 600,
  "sort_order": 0,
  "settles_variable_vacation_pay": True,
}


def invalid(field: str, message: str) -> dict[str, Any]:
  return {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": field, "message": message}}


class Payslip:
  """The payslip of an employee on sammalöneregeln, written to by its signed-in user."""

  def __init__(self, world: World) -> None:
    self.world, self.session = world, world.session

  async def rule(self, rule: str) -> None:
    await self.session.execute(text("UPDATE employees SET vacation_rule = :r WHERE id = CAST(:e AS uuid)"), {"r": rule, "e": self.world.employee})

  async def create(self, body: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
    return await run_with_actor(CommitActor(type="user", user_id=self.world.user.id), lambda: self.world.create(body, dry_run=dry_run))

  async def records(self) -> list[dict[str, Any]]:
    found = await self.session.execute(
      text("SELECT * FROM audit_log WHERE new_state->>'guard' = :g AND company_id = :c"),
      {"g": VARIABLE_VACATION_PAY_WITH_SALARY_GUARD, "c": self.world.company},
    )
    return [dict(r) for r in found.mappings()]

  async def stored(self, *, marked: bool = True) -> str:
    return await self.world.line(**{**PAID_WITH_SALARY, "is_vacation_basis": False, "account_number": None, "settles_variable_vacation_pay": marked})


@pytest_asyncio.fixture
async def payslip(world: World) -> Payslip:
  payslip = Payslip(world)
  await payslip.rule("sammaloneregeln")
  return payslip


async def _record_refused(payslip: Payslip, monkeypatch: pytest.MonkeyPatch) -> None:
  await refuse(payslip.session, "audit_log", "BEFORE INSERT")


async def _connection_lost(payslip: Payslip, monkeypatch: pytest.MonkeyPatch) -> None:
  async def lost(*_: Any, **__: Any) -> None:
    raise OSError("network")

  monkeypatch.setattr("api.salary.sammaloneregeln_kollektivavtal_record._insert", lost)


class TestCreatePayslipLine:
  async def test_stores_the_mark_and_records_the_confirmation(self, payslip: Payslip) -> None:
    result = await payslip.create(PAID_WITH_SALARY)
    assert result["ok"] is True, result
    assert result["data"]["settles_variable_vacation_pay"] is True
    line_id = result["data"]["id"]
    stored = await row(payslip.session, "salary_line_items", line_id)
    assert (stored["item_type"], stored["amount"], stored["is_vacation_basis"], stored["settles_variable_vacation_pay"]) == (
      "semesterersattning",
      600,
      False,
      True,
    )
    # The confirmation carries the id the row was then inserted with.
    [record] = await payslip.records()
    world = payslip.world
    assert (record["user_id"], record["company_id"], record["action"], record["table_name"], str(record["record_id"]), record["actor_type"]) == (
      world.user.id,
      world.company,
      "GUARD_BYPASSED",
      "salary_line_items",
      line_id,
      "user",
    )
    ids = {"employee_id": world.employee, "salary_run_id": world.run, "salary_line_item_id": line_id}
    assert record["new_state"].items() >= {"guard": VARIABLE_VACATION_PAY_WITH_SALARY_GUARD, "reason": "kollektivavtal", **ids}.items()
    # Ids only: never the amount. The random ids go first, so one that happens to hold the digits 600 cannot fail this.
    said = json.dumps([record["new_state"], record["description"]])
    assert "600" not in re.sub(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", "", said)

  @pytest.mark.parametrize("fail", [_record_refused, _connection_lost])
  async def test_writes_no_line_and_fails_when_the_confirmation_cannot_be_recorded(
    self, payslip: Payslip, monkeypatch: pytest.MonkeyPatch, fail: Callable[[Payslip, pytest.MonkeyPatch], Awaitable[None]]
  ) -> None:
    await fail(payslip, monkeypatch)
    result = await payslip.create(PAID_WITH_SALARY)
    assert result == {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": VARIABLE_VACATION_PAY_WITH_SALARY_RECORD_MESSAGE}}
    assert await payslip.world.lines() == 0

  async def test_fails_when_the_line_cannot_be_inserted_after_its_confirmation(self, payslip: Payslip) -> None:
    await refuse(payslip.session, "salary_line_items", "BEFORE INSERT", message="insert failed")
    result = await payslip.create(PAID_WITH_SALARY)
    assert (result["ok"], result["code"]) == (False, "INTERNAL_ERROR")
    assert "insert failed" in result["details"]["message"]
    assert len(await payslip.records()) == 1
    assert await payslip.world.lines() == 0

  async def test_a_dry_run_judges_the_row_and_records_nothing(self, payslip: Payslip) -> None:
    result = await payslip.create(PAID_WITH_SALARY, dry_run=True)
    assert result["ok"] is True, result
    assert (result["data"]["id"], result["data"]["settles_variable_vacation_pay"]) == (None, True)
    assert (await payslip.world.lines(), await payslip.records()) == (0, [])

  async def test_refuses_the_mark_on_any_other_type(self, payslip: Payslip) -> None:
    result = await payslip.create({**PAID_WITH_SALARY, "item_type": "bonus"})
    assert result == invalid("settles_variable_vacation_pay", VARIABLE_VACATION_PAY_WITH_SALARY_TYPE_MESSAGE)
    assert await payslip.world.lines() == 0

  async def test_refuses_an_amount_that_is_not_above_zero(self, payslip: Payslip) -> None:
    assert await payslip.create({**PAID_WITH_SALARY, "amount": -600}) == invalid("amount", VARIABLE_VACATION_PAY_WITH_SALARY_AMOUNT_MESSAGE)

  @pytest.mark.parametrize("rule", ["procentregeln", "semesterersattning", "none"])
  async def test_refuses_an_employee_who_is_not_on_sammaloneregeln(self, payslip: Payslip, rule: str) -> None:
    await payslip.rule(rule)
    assert await payslip.create(PAID_WITH_SALARY) == invalid("settles_variable_vacation_pay", VARIABLE_VACATION_PAY_WITH_SALARY_RULE_MESSAGE)
    assert (await payslip.world.lines(), await payslip.records()) == (0, [])

  async def test_a_row_without_the_mark_is_written_as_before(self, payslip: Payslip) -> None:
    result = await payslip.create({key: value for key, value in PAID_WITH_SALARY.items() if key != "settles_variable_vacation_pay"})
    assert result["ok"] is True, result
    assert "settles_variable_vacation_pay" not in result["data"]
    assert (await row(payslip.session, "salary_line_items", result["data"]["id"]))["settles_variable_vacation_pay"] is False
    assert await payslip.records() == []


class TestUpdatePayslipLine:
  async def test_the_mark_is_not_an_edit_the_update_schema_drops_it(self) -> None:
    assert "settles_variable_vacation_pay" not in UpdateSalaryLineItemSchema.model_validate({"settles_variable_vacation_pay": True}).model_dump()

  async def test_refuses_to_retype_a_marked_row_and_lets_an_unmarked_one_change_type(self, payslip: Payslip) -> None:
    marked, unmarked = await payslip.stored(), await payslip.stored(marked=False)
    assert await payslip.world.update(marked, {"item_type": "bonus"}) == invalid("item_type", VARIABLE_VACATION_PAY_WITH_SALARY_RETYPE_MESSAGE)
    assert (await payslip.world.update(unmarked, {"item_type": "bonus"}))["ok"] is True
    assert [(await row(payslip.session, "salary_line_items", i))["item_type"] for i in (marked, unmarked)] == ["semesterersattning", "bonus"]

  @pytest.mark.parametrize(("dry_run", "stored_amount"), [(False, 720), (True, 600)])
  async def test_an_amount_edit_of_a_marked_row_answers_with_the_mark(self, payslip: Payslip, dry_run: bool, stored_amount: int) -> None:
    line_id = await payslip.stored()
    result = await payslip.world.update(line_id, {"amount": 720}, dry_run=dry_run)
    assert result["ok"] is True, result
    assert (result["data"]["amount"], result["data"]["settles_variable_vacation_pay"]) == (720, True)
    after = await row(payslip.session, "salary_line_items", line_id)
    assert (after["amount"], after["settles_variable_vacation_pay"]) == (stored_amount, True)

  async def test_an_edit_of_an_unmarked_row_answers_without_the_mark(self, payslip: Payslip) -> None:
    result = await payslip.world.update(await payslip.stored(marked=False), {"amount": 720})
    assert result["ok"] is True, result
    assert "settles_variable_vacation_pay" not in result["data"]
