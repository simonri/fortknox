"""Port of src/lib/salary/__tests__/payslip-lines.test.ts (32 cases): the payslip line commands behind the internal
routes, v1 and the MCP executor: draft gate, run-membership check, roundOre money math, account auto-resolution,
engångsskatt and semester category validation, and the lines the calculation owns (#3185).

The TS queued the Supabase reads and asserted which tables were touched; here the run, roster and lines are real rows
and each case asserts what is stored afterwards. "Before reading anything" is asserted with a run id that does not
exist: had the command read the run, it would answer SALARY_RUN_NOT_FOUND instead.
"""

from datetime import date
from typing import Any, ClassVar
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.salary.payslip_lines import create_payslip_line, delete_payslip_line, update_payslip_line
from api.tests.salary.conftest import count, insert_employee, insert_line_item, insert_row, insert_run, insert_run_employee, row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BASE_INPUT: dict[str, Any] = {
  "item_type": "bonus",
  "description": "Kvartalsbonus",
  "amount": 5000,
  "is_taxable": True,
  "is_avgift_basis": True,
  "is_vacation_basis": True,
  "is_gross_deduction": False,
  "is_net_deduction": False,
  "sort_order": 0,
}
VACATION_INPUT = {**BASE_INPUT, "item_type": "vacation", "description": "Semester", "quantity": 2, "amount": -3000}


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, run_id: UUID, employee_id: UUID, sre: UUID) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.run = str(run_id)
    self.employee = str(employee_id)
    self.sre = sre

  async def line(self, **values: Any) -> str:
    """A line on the run's employee: the TS's EXISTING_LINE (a bonus, 5000 on 7210) with overrides."""
    fields = {"item_type": "bonus", "description": "Kvartalsbonus", "amount": 5000, "account_number": "7210", "sort_order": 0, **values}
    return str(await insert_line_item(self.session, self.company, self.sre, **fields))

  async def lines(self) -> int:
    return await count(self.session, "SELECT count(*) FROM salary_line_items WHERE salary_run_employee_id = :s", s=self.sre)

  async def create(self, body: dict[str, Any], *, target: dict[str, str] | None = None, dry_run: bool = False, run: str | None = None) -> dict[str, Any]:
    return await create_payslip_line(
      self.session,
      company_id=self.company,
      salary_run_id=run or self.run,
      target=target or {"employeeId": self.employee},
      body=body,
      dry_run=dry_run,
    )

  async def update(self, line_id: str, patch: dict[str, Any], *, dry_run: bool = False, run: str | None = None) -> dict[str, Any]:
    return await update_payslip_line(self.session, company_id=self.company, salary_run_id=run or self.run, line_id=line_id, patch=patch, dry_run=dry_run)

  async def delete(self, line_id: str, *, dry_run: bool = False) -> dict[str, Any]:
    return await delete_payslip_line(self.session, company_id=self.company, salary_run_id=self.run, line_id=line_id, dry_run=dry_run)


async def _world(session: AsyncSession, company: UUID, user: User, status: str = "draft", period_month: int = 7) -> World:
  run_id = await insert_run(session, company, user.id, status=status, period_month=period_month)
  employee_id = await insert_employee(session, company, user.id)
  sre = await insert_run_employee(session, company, run_id, employee_id)
  return World(session, company, user, run_id, employee_id, sre)


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> World:
  return await _world(session, company, user)


class TestCreatePayslipLine:
  async def test_returns_salary_run_not_found_when_the_run_is_missing(self, world: World) -> None:
    assert await world.create(BASE_INPUT, run=str(uuid4())) == {"ok": False, "code": "SALARY_RUN_NOT_FOUND"}

  async def test_returns_not_draft_with_the_current_status_once_the_run_advanced(self, session: AsyncSession, company: UUID, user: User) -> None:
    review = await _world(session, company, user, status="review")
    result = await review.create(BASE_INPUT)
    assert (result["ok"], result["code"], result["details"]) == (False, "SALARY_RUN_LINE_NOT_DRAFT", {"current_status": "review"})

  async def test_returns_salary_run_employee_not_found_when_the_employee_is_not_in_the_run(self, world: World) -> None:
    assert await world.create(BASE_INPUT, target={"employeeId": str(uuid4())}) == {"ok": False, "code": "SALARY_RUN_EMPLOYEE_NOT_FOUND"}

  async def test_creates_a_line_with_round_ore_money_math_and_no_cached_account(self, world: World) -> None:
    # 1.005 is the exact-half value where naive Math.round(x*100)/100 fails (rounds down to 1.00); roundOre gives 1.01.
    result = await world.create({**BASE_INPUT, "amount": 1.005}, target={"salaryRunEmployeeId": str(world.sre)})
    assert result["ok"] is True
    stored = await row(world.session, "salary_line_items", result["data"]["id"])
    assert (str(stored["amount"]), stored["account_number"], stored["salary_run_employee_id"]) == ("1.01", None, world.sre)

  async def test_dry_run_validates_and_returns_the_would_be_row_without_inserting(self, world: World) -> None:
    result = await world.create({**BASE_INPUT, "amount": 1.005}, dry_run=True)
    assert result["ok"] is True
    assert result["data"]["id"] is None
    assert result["data"]["amount"] == 1.01
    assert result["data"]["account_number"] is None
    assert await world.lines() == 0


class TestUpdatePayslipLine:
  async def test_returns_salary_line_not_found_when_the_line_belongs_to_a_different_run(self, session: AsyncSession, company: UUID, user: User) -> None:
    mine = await _world(session, company, user)
    other = await _world(session, company, user, period_month=8)
    line_id = await other.line()
    assert await mine.update(line_id, {"amount": 6000}) == {"ok": False, "code": "SALARY_LINE_NOT_FOUND"}
    assert (await row(session, "salary_line_items", line_id))["amount"] == 5000

  async def test_rounds_a_patched_amount_via_round_ore_and_returns_the_updated_row(self, world: World) -> None:
    line_id = await world.line()
    result = await world.update(line_id, {"amount": 1.005})
    assert result["ok"] is True
    assert result["data"]["amount"] == 1.01
    assert str((await row(world.session, "salary_line_items", line_id))["amount"]) == "1.01"

  async def test_dry_run_returns_the_merged_row_without_writing(self, world: World) -> None:
    line_id = await world.line()
    result = await world.update(line_id, {"amount": 1.005, "description": "Justerad bonus"}, dry_run=True)
    assert result["ok"] is True
    assert (result["data"]["amount"], result["data"]["description"]) == (1.01, "Justerad bonus")
    stored = await row(world.session, "salary_line_items", line_id)
    assert (stored["amount"], stored["description"]) == (5000, "Kvartalsbonus")

  async def test_gates_on_draft_status(self, session: AsyncSession, company: UUID, user: User) -> None:
    booked = await _world(session, company, user, status="booked")
    line_id = await booked.line()
    result = await booked.update(line_id, {"amount": 6000})
    assert (result["ok"], result["code"]) == (False, "SALARY_RUN_LINE_NOT_DRAFT")


class TestDeletePayslipLine:
  async def test_deletes_a_line_in_a_draft_run(self, world: World) -> None:
    line_id = await world.line()
    assert await world.delete(line_id) == {"ok": True, "data": {"deleted": True, "salary_line_item_id": line_id}}
    assert await world.lines() == 0

  async def test_dry_run_verifies_gates_without_deleting(self, world: World) -> None:
    line_id = await world.line()
    assert (await world.delete(line_id, dry_run=True))["ok"] is True
    assert await world.lines() == 1

  async def test_returns_salary_line_not_found_for_a_missing_line(self, world: World) -> None:
    assert await world.delete(str(uuid4())) == {"ok": False, "code": "SALARY_LINE_NOT_FOUND"}


class TestOneOffTax:
  async def test_passes_the_percentage_through_to_the_row_on_create(self, world: World) -> None:
    result = await world.create({**BASE_INPUT, "one_off_tax_percent": 30}, dry_run=True)
    assert result["ok"] is True
    assert result["data"]["one_off_tax_percent"] == 30

  async def test_stores_null_when_no_percentage_is_given(self, world: World) -> None:
    result = await world.create(BASE_INPUT, dry_run=True)
    assert result["ok"] is True
    assert result["data"]["one_off_tax_percent"] is None

  async def test_refuses_a_percentage_on_a_net_deduction_line_at_create_before_any_write(self, world: World) -> None:
    result = await world.create({**BASE_INPUT, "item_type": "net_deduction_union", "amount": -300, "is_net_deduction": True, "one_off_tax_percent": 30})
    assert (result["ok"], result["code"], result["details"]["field"]) == (False, "VALIDATION_ERROR", "one_off_tax_percent")
    assert await world.lines() == 0

  async def test_validates_one_off_tax_against_the_merged_line_before_a_sparse_update(self, world: World) -> None:
    line_id = await world.line(one_off_tax_percent=34)
    result = await world.update(line_id, {"item_type": "net_deduction_other", "amount": -100}, dry_run=True)
    assert (result["ok"], result["code"]) == (False, "VALIDATION_ERROR")

  async def test_lets_the_same_sparse_update_through_when_it_also_clears_the_percentage(self, world: World) -> None:
    line_id = await world.line(one_off_tax_percent=34)
    result = await world.update(line_id, {"item_type": "net_deduction_other", "amount": -100, "one_off_tax_percent": None}, dry_run=True)
    assert result["ok"] is True
    assert result["data"]["one_off_tax_percent"] is None


class TestVacationCategory:
  async def _saved_vacation_line(self, world: World) -> str:
    return await world.line(item_type="vacation", description="Semester", amount=-3000, vacation_category="saved", vacation_saved_year="2025")

  async def test_stores_the_category_and_saved_year_on_a_vacation_line(self, world: World) -> None:
    result = await world.create({**VACATION_INPUT, "vacation_category": "saved", "vacation_saved_year": "2025"}, target={"salaryRunEmployeeId": str(world.sre)})
    assert result["ok"] is True
    stored = await row(world.session, "salary_line_items", result["data"]["id"])
    assert (stored["item_type"], stored["vacation_category"], stored["vacation_saved_year"]) == ("vacation", "saved", "2025")

  async def test_writes_null_for_both_columns_when_the_caller_sends_neither(self, world: World) -> None:
    result = await world.create(VACATION_INPUT, target={"salaryRunEmployeeId": str(world.sre)})
    assert result["ok"] is True
    stored = await row(world.session, "salary_line_items", result["data"]["id"])
    assert (stored["vacation_category"], stored["vacation_saved_year"]) == (None, None)

  async def test_refuses_a_category_on_a_non_vacation_line_before_writing(self, world: World) -> None:
    result = await world.create({**BASE_INPUT, "vacation_category": "paid"}, target={"salaryRunEmployeeId": str(world.sre)})
    assert (result["ok"], result["code"], result["details"]["field"]) == (False, "VALIDATION_ERROR", "vacation_category")
    assert await world.lines() == 0

  async def test_refuses_a_saved_year_without_category_saved(self, world: World) -> None:
    result = await world.create({**VACATION_INPUT, "vacation_category": "paid", "vacation_saved_year": "2025"})
    assert (result["ok"], result["code"]) == (False, "VALIDATION_ERROR")

  async def test_validates_the_merged_row_on_update_a_category_patch_onto_a_bonus_line_is_refused(self, world: World) -> None:
    line_id = await world.line()
    result = await world.update(line_id, {"vacation_category": "unpaid"})
    assert (result["ok"], result["details"]["field"]) == (False, "vacation_category")
    assert (await row(world.session, "salary_line_items", line_id))["vacation_category"] is None

  async def test_accepts_a_category_patch_on_a_vacation_line_and_clears_it_with_null(self, world: World) -> None:
    line_id = await self._saved_vacation_line(world)
    result = await world.update(line_id, {"vacation_category": None, "vacation_saved_year": None})
    assert result["ok"] is True
    stored = await row(world.session, "salary_line_items", line_id)
    assert (stored["vacation_category"], stored["vacation_saved_year"]) == (None, None)

  @pytest.mark.parametrize("category", [None, "unpaid"])
  async def test_a_category_patch_alone_off_saved_retires_the_origin_year(self, world: World, category: str | None) -> None:
    line_id = await self._saved_vacation_line(world)
    result = await world.update(line_id, {"vacation_category": category})
    assert result["ok"] is True
    stored = await row(world.session, "salary_line_items", line_id)
    assert (stored["vacation_category"], stored["vacation_saved_year"]) == (category, None)

  async def test_keeps_an_explicitly_patched_saved_year_and_refuses_it_without_category_saved(self, world: World) -> None:
    line_id = await self._saved_vacation_line(world)
    result = await world.update(line_id, {"vacation_category": None, "vacation_saved_year": "2024"})
    assert (result["ok"], result["details"]["field"]) == (False, "vacation_category")
    stored = await row(world.session, "salary_line_items", line_id)
    assert (stored["vacation_category"], stored["vacation_saved_year"]) == ("saved", "2025")


class TestLinesTheCalculationOwns:
  @pytest.mark.parametrize("item_type", ["overtime_50", "overtime_100", "ob_weekend", "ob_night", "sick_karens", "vab", "unpaid_leave"])
  async def test_refuses_a_hand_added_calculated_line_before_reading_or_writing_anything(self, world: World, item_type: str) -> None:
    result = await world.create({**BASE_INPUT, "item_type": item_type}, run=str(uuid4()))
    assert result == {"ok": False, "code": "SALARY_LINE_CALCULATED", "details": {"item_type": item_type}}

  async def test_still_adds_a_one_off_overtid_amount_on_item_type_overtime(self, world: World) -> None:
    result = await world.create({**BASE_INPUT, "item_type": "overtime", "description": "Övertid 50 %", "amount": 1800})
    assert result["ok"] is True
    assert await world.lines() == 1

  @pytest.mark.parametrize(
    ("label", "fields"),
    [
      ("a derived OB row", {"item_type": "ob_night"}),
      ("a derived sick row", {"item_type": "sick_day2_14"}),
      ("a förmån row", {"item_type": "benefit_car", "source_benefit_id": "benefit"}),
      ("a recurring-line row", {"item_type": "net_deduction_union", "source_recurring_line_id": "recurring"}),
      ("the engine semesterersättning row", {"item_type": "semesterersattning", "calculation_source": "vacation_compensation"}),
      ("the öresavrundning row", {"item_type": "oresavrundning"}),
    ],
  )
  async def test_refuses_editing_a_row_the_next_calculation_would_overwrite(self, world: World, label: str, fields: dict[str, Any]) -> None:
    values = dict(fields)
    if values.get("source_benefit_id") == "benefit":
      values["source_benefit_id"] = await insert_row(
        world.session,
        "employee_benefits",
        {
          "employee_id": UUID(world.employee),
          "company_id": world.company,
          "user_id": world.user.id,
          "benefit_type": "other",
          "description": "Förmån",
          "monthly_value": 500,
          "valid_from": date(2026, 1, 1),
        },
      )
    if values.get("source_recurring_line_id") == "recurring":
      values["source_recurring_line_id"] = await insert_row(
        world.session,
        "employee_recurring_lines",
        {
          "employee_id": UUID(world.employee),
          "company_id": world.company,
          "user_id": world.user.id,
          "item_type": "net_deduction_union",
          "description": "Fackavgift",
          "amount": -300,
          "valid_from": date(2026, 1, 1),
        },
      )
    line_id = await world.line(**values)

    result = await world.update(line_id, {"amount": 1234})

    assert result == {"ok": False, "code": "SALARY_LINE_CALCULATED", "details": {"salary_line_item_id": line_id, "item_type": fields["item_type"]}}
    assert (await row(world.session, "salary_line_items", line_id))["amount"] == 5000

  async def test_refuses_a_patch_that_turns_a_manual_line_into_a_calculated_type_before_reading_anything(self, world: World) -> None:
    line_id = str(uuid4())
    result = await world.update(line_id, {"item_type": "overtime_100"}, run=str(uuid4()))
    assert result == {"ok": False, "code": "SALARY_LINE_CALCULATED", "details": {"salary_line_item_id": line_id, "item_type": "overtime_100"}}

  async def test_refuses_deleting_a_derived_row_which_the_next_calculation_would_bring_back(self, world: World) -> None:
    line_id = await world.line(item_type="sick_karens")
    assert await world.delete(line_id) == {
      "ok": False,
      "code": "SALARY_LINE_CALCULATED",
      "details": {"salary_line_item_id": line_id, "item_type": "sick_karens"},
    }
    assert await world.lines() == 1

  async def test_still_deletes_a_hand_entered_semesterersattning_line(self, world: World) -> None:
    line_id = await world.line(item_type="semesterersattning", calculation_source=None)
    assert (await world.delete(line_id))["ok"] is True
    assert await world.lines() == 0

  async def test_reads_the_provenance_columns_but_never_returns_them_in_the_row(self, world: World) -> None:
    line_id = await world.line(calculation_source=None, source_benefit_id=None, source_recurring_line_id=None)
    result = await world.update(line_id, {"amount": 5500}, dry_run=True)
    assert result["ok"] is True
    for column in ("calculation_source", "source_benefit_id", "source_recurring_line_id"):
      assert column not in result["data"]


class TestTheTypeDecidesTheRow:
  """The account, the flags and the sign follow the item type (salary.delta.02)."""

  async def test_clears_the_stored_account_and_moves_the_flags_when_the_type_changes(self, world: World) -> None:
    line_id = await world.line()
    result = await world.update(line_id, {"item_type": "net_deduction_other", "amount": -300})
    assert result["ok"] is True
    stored = await row(world.session, "salary_line_items", line_id)
    assert (stored["account_number"], stored["is_taxable"], stored["is_net_deduction"]) == (None, False, True)

  async def test_keeps_the_account_when_the_type_stays_or_the_patch_names_one(self, world: World) -> None:
    kept, named = await world.line(), await world.line()
    await world.update(kept, {"amount": 6000})
    await world.update(named, {"item_type": "commission", "account_number": "7211"})
    assert [(await row(world.session, "salary_line_items", i))["account_number"] for i in (kept, named)] == ["7210", "7211"]

  async def test_refuses_an_account_the_run_books_itself(self, world: World) -> None:
    created = await world.create({**BASE_INPUT, "account_number": "2710"}, dry_run=True)
    line_id = await world.line()
    updated = await world.update(line_id, {"account_number": "2731"})
    for result in (created, updated):
      assert (result["ok"], result["code"], result["details"]["field"]) == (False, "VALIDATION_ERROR", "account_number")
    assert (await row(world.session, "salary_line_items", line_id))["account_number"] == "7210"

  async def test_lets_an_unrelated_patch_through_on_a_0_kr_row_stored_before_the_rule(self, world: World) -> None:
    line_id = await world.line(amount=0)
    assert (await world.update(line_id, {"description": "Ny text"}))["ok"] is True
    assert (await world.update(line_id, {"quantity": 2}))["code"] == "VALIDATION_ERROR"


class TestThePayslipsOwnBasePay:
  """crm#1331: the own Grundlön or Timlön is the calculation's; the other base type is pay on top."""

  async def test_refuses_the_own_base_type_and_adds_the_other(self, world: World) -> None:
    own = await world.create({**BASE_INPUT, "item_type": "monthly_salary"})
    assert (own["ok"], own["details"]["field"]) == (False, "item_type")
    assert "Extra timmar läggs som Timlön" in own["details"]["message"]
    assert (await world.create({**BASE_INPUT, "item_type": "hourly_salary", "description": "Extra timmar"}))["ok"] is True

  async def test_refuses_the_employees_current_pay_type_too(self, world: World) -> None:
    await world.session.execute(text("UPDATE employees SET salary_type = 'hourly' WHERE id = :e"), {"e": world.employee})
    line_id = await world.line()
    result = await world.update(line_id, {"item_type": "hourly_salary"})
    assert (result["ok"], result["details"]["field"]) == (False, "item_type")


class TestVariableVacationPayWithSalary:
  """settles_variable_vacation_pay: only a positive semesterersättning for a sammalöneregeln employee, confirmed first."""

  BODY: ClassVar[dict[str, Any]] = {**BASE_INPUT, "item_type": "semesterersattning", "amount": 1200, "settles_variable_vacation_pay": True}

  async def _rule(self, world: World, rule: str) -> None:
    await world.session.execute(text("UPDATE employees SET vacation_rule = :r WHERE id = :e"), {"r": rule, "e": world.employee})

  async def test_stores_the_mark_with_the_confirmation_under_the_rows_id(self, world: World) -> None:
    await self._rule(world, "sammaloneregeln")
    result = await world.create(self.BODY)
    assert result["ok"] is True, result
    assert result["data"]["settles_variable_vacation_pay"] is True
    line_id = result["data"]["id"]
    assert (await row(world.session, "salary_line_items", line_id))["settles_variable_vacation_pay"] is True
    assert await count(world.session, "SELECT count(*) FROM audit_log WHERE record_id = :id AND new_state->>'reason' = 'kollektivavtal'", id=line_id) == 1
    # Edited, it stays marked; it never changes type.
    assert (await world.update(line_id, {"amount": 1300}))["data"]["settles_variable_vacation_pay"] is True
    assert (await world.update(line_id, {"item_type": "bonus"}))["details"]["field"] == "item_type"

  async def test_refuses_another_type_a_non_positive_amount_and_procentregeln(self, world: World) -> None:
    await self._rule(world, "procentregeln")
    for body, field in (
      ({**self.BODY, "item_type": "bonus"}, "settles_variable_vacation_pay"),
      ({**self.BODY, "amount": -5}, "amount"),
      (self.BODY, "settles_variable_vacation_pay"),
    ):
      result = await world.create(body)
      assert (result["ok"], result["details"]["field"]) == (False, field)
    assert await world.lines() == 0


class TestEveryWriteClearsTheCalculation:
  async def test_create_update_and_delete_clear_it_and_a_dry_run_does_not(self, world: World) -> None:
    async def calculated() -> bool:
      return (await row(world.session, "salary_run_employees", world.sre))["calculation_breakdown"] is not None

    async def calculate() -> None:
      await world.session.execute(text("UPDATE salary_run_employees SET calculation_breakdown = '{}' WHERE id = :s"), {"s": world.sre})

    line_id = await world.line()
    await calculate()
    await world.create(BASE_INPUT, dry_run=True)
    await world.update(line_id, {"amount": 1}, dry_run=True)
    await world.delete(line_id, dry_run=True)
    assert await calculated()
    await world.create(BASE_INPUT)
    assert not await calculated()
    await calculate()
    await world.update(line_id, {"amount": 1})
    assert not await calculated()
    await calculate()
    await world.delete(line_id)
    assert not await calculated()
