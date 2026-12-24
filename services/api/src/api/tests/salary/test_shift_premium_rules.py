"""Port of src/lib/salary/__tests__/shift-premium-rules.test.ts (22 cases), on real rows: row normalisation (TIME and
NUMERIC shapes), the company and pay-form checks on named employees, the merged-state rules on update (scope, amount form,
validity) and the delete that becomes a deactivation once a payslip line derives from the rule."""

from datetime import date, time
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.api_schemas.salary import CreateShiftPremiumRuleSchema, UpdateShiftPremiumRuleSchema
from api.common.zod import safe_parse, zod_output
from api.models.user import User
from api.salary import shift_premium_rules as module
from api.salary.shift_premium_rules import (
  check_named_employees,
  create_shift_premium_rule,
  delete_shift_premium_rule,
  list_shift_premium_rules,
  to_clock_time,
  update_shift_premium_rule,
)
from api.tests.salary.conftest import count, insert_employee, insert_line_item, insert_row, insert_run, insert_run_employee, refuse, rename_table, row
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession

STORED: dict[str, Any] = {
  "name": "OB helg",
  "applies_to_all_employees": True,
  "applies_to_employee_ids": [],
  "day_of_week": [7, 6],
  "start_time": time(0),
  "end_time": time(23, 59),
  "amount_form": "percent_of_hourly",
  "premium_percent": 100,
  "hourly_divisor": 166,
  "valid_from": date(2026, 4, 1),
  "item_type": "ob_weekend",
  "priority": 5,
}
AMOUNTS = ("amount_form", "premium_percent", "monthly_divisor", "sek_per_hour", "hourly_divisor")


def parse(schema: Any, body: dict[str, Any]) -> dict[str, Any]:
  parsed = safe_parse(schema, body)
  assert parsed.success, parsed.error
  return zod_output(parsed.data)


class Rules:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user

  async def store(self, company: UUID | None = None, **values: Any) -> UUID:
    return await insert_row(self.session, "shift_premium_rules", {"company_id": company or self.company, **STORED, **values})

  async def employee(self, salary_type: str = "monthly", *, company: UUID | None = None) -> str:
    pay = {"hourly_rate": 200} if salary_type == "hourly" else {}
    return str(await insert_employee(self.session, company or self.company, self.user.id, salary_type=salary_type, **pay))

  async def foreign(self) -> UUID:
    return await make_company(self.session, self.user, active=False)

  async def create(self, input_: dict[str, Any]) -> dict[str, Any]:
    return await create_shift_premium_rule(self.session, company_id=self.company, user_id=self.user.id, input_=input_)

  async def update(self, rule: UUID, input_: dict[str, Any]) -> dict[str, Any]:
    return await update_shift_premium_rule(self.session, company_id=self.company, rule_id=str(rule), input_=input_)

  async def delete(self, rule: UUID) -> dict[str, Any]:
    return await delete_shift_premium_rule(self.session, company_id=self.company, rule_id=str(rule))

  async def count(self) -> int:
    return await count(self.session, "SELECT count(*) FROM shift_premium_rules WHERE company_id = :c", c=self.company)

  async def assert_refused(self, rule: UUID, input_: dict[str, Any], code: str) -> dict[str, Any]:
    """The update answers `code` and leaves the row as it was."""
    before = await row(self.session, "shift_premium_rules", rule)
    result = await self.update(rule, input_)
    assert (result["ok"], result.get("code")) == (False, code)
    assert await row(self.session, "shift_premium_rules", rule) == before
    return result


@pytest_asyncio.fixture
async def rules(session: AsyncSession, company: UUID, user: User) -> Rules:
  return Rules(session, company, user)


class TestToClockTime:
  def test_drops_seconds_from_postgres_time_and_passes_hh_mm_through(self) -> None:
    assert to_clock_time("22:00:00") == "22:00"
    assert to_clock_time("06:30") == "06:30"


@pytest.mark.asyncio
class TestListShiftPremiumRules:
  async def test_normalises_times_numerics_and_weekday_order(self, rules: Rules) -> None:
    rule = await rules.store()
    await rules.store(await rules.foreign())
    result = await list_shift_premium_rules(rules.session, company_id=rules.company)
    assert result["ok"] is True
    [listed] = result["data"]
    expected = {
      "id": str(rule),
      "start_time": "00:00",
      "end_time": "23:59",
      "amount_form": "percent_of_hourly",
      "premium_percent": 100,
      "hourly_divisor": 166,
      "monthly_divisor": None,
      "sek_per_hour": None,
      "valid_from": "2026-04-01",
      "valid_to": None,
      "day_of_week": [6, 7],
    }
    assert {key: listed[key] for key in expected} == expected

  async def test_maps_a_database_error_to_internal_error(self, rules: Rules) -> None:
    await rename_table(rules.session, "shift_premium_rules")
    result = await list_shift_premium_rules(rules.session, company_id=rules.company)
    assert (result["ok"], result["code"]) == (False, "INTERNAL_ERROR")


@pytest.mark.asyncio
class TestCheckNamedEmployees:
  async def test_skips_the_lookup_for_an_empty_list(self, rules: Rules) -> None:
    await rename_table(rules.session, "employees")
    assert await check_named_employees(rules.session, rules.company, []) == {"ok": True, "data": {"foreign": [], "hourly": []}}

  async def test_returns_the_ids_the_company_does_not_own_and_the_hourly_paid_ones(self, rules: Rules) -> None:
    hourly, foreign = await rules.employee("hourly"), await rules.employee(company=await rules.foreign())
    result = await check_named_employees(rules.session, rules.company, [hourly, foreign])
    assert result == {"ok": True, "data": {"foreign": [foreign], "hourly": [hourly]}}


def create_input(employee: str, **over: Any) -> dict[str, Any]:
  return parse(
    CreateShiftPremiumRuleSchema,
    {
      "name": "OB helg",
      "day_of_week": [7, 6],
      "start_time": "00:00",
      "end_time": "23:59",
      "premium_percent": 100,
      "valid_from": "2026-04-01",
      "item_type": "ob_weekend",
      "priority": 5,
      "applies_to_all_employees": False,
      "applies_to_employee_ids": [employee],
      **over,
    },
  )


@pytest.mark.asyncio
class TestCreateShiftPremiumRule:
  async def test_refuses_a_foreign_employee_before_inserting(self, rules: Rules) -> None:
    foreign = await rules.employee(company=await rules.foreign())
    result = await rules.create(create_input(foreign))
    assert result == {"ok": False, "code": "SHIFT_PREMIUM_RULE_EMPLOYEE_NOT_FOUND", "details": {"missing_employee_ids": [foreign]}}
    assert await rules.count() == 0

  async def test_refuses_an_hourly_paid_employee_on_a_monthly_divisor_rule(self, rules: Rules) -> None:
    hourly = await rules.employee("hourly")
    result = await rules.create(create_input(hourly, amount_form="monthly_divisor", premium_percent=None, monthly_divisor=480))
    assert result == {"ok": False, "code": "SHIFT_PREMIUM_RULE_HOURLY_EMPLOYEE", "details": {"hourly_employee_ids": [hourly]}}
    assert await rules.count() == 0

  async def test_inserts_with_sorted_weekdays_the_form_fields_and_the_creator(self, rules: Rules) -> None:
    employee = await rules.employee()
    result = await rules.create(create_input(employee))
    assert result["ok"] is True
    stored = await row(rules.session, "shift_premium_rules", result["data"]["id"])
    expected = {
      "day_of_week": [6, 7],
      "created_by": rules.user.id,
      "company_id": rules.company,
      "amount_form": "percent_of_hourly",
      "premium_percent": 100,
      "monthly_divisor": None,
      "sek_per_hour": None,
      "hourly_divisor": None,
      "valid_from": date(2026, 4, 1),
      "valid_to": None,
      "applies_to_employee_ids": [UUID(employee)],
    }
    assert {key: stored[key] for key in expected} == expected

  async def test_maps_a_check_violation_to_validation_error(self, rules: Rules) -> None:
    await refuse(rules.session, "shift_premium_rules", "BEFORE INSERT", message="check", errcode="23514")
    result = await rules.create(create_input(await rules.employee()))
    assert (result["ok"], result["code"]) == (False, "VALIDATION_ERROR")


class TestCreateShiftPremiumRuleSchema:
  BASE: dict[str, Any] = {
    "name": "OB kväll",
    "day_of_week": [1, 2, 3, 4, 5],
    "start_time": "18:00",
    "end_time": "06:00",
    "valid_from": "2025-04-01",
    "item_type": "ob_weekday_evening",
  }

  def first_path(self, **over: Any) -> list[Any]:
    parsed = safe_parse(CreateShiftPremiumRuleSchema, {**self.BASE, **over})
    assert parsed.success is False
    return list(parsed.error.issues[0].path)

  def test_takes_exactly_the_field_of_the_form(self) -> None:
    # percent_of_hourly is the default form.
    for over in (
      {"amount_form": "monthly_divisor", "monthly_divisor": 480},
      {"amount_form": "sek_per_hour", "sek_per_hour": 27.59},
      {"premium_percent": 50, "hourly_divisor": 166},
    ):
      assert safe_parse(CreateShiftPremiumRuleSchema, {**self.BASE, **over}).success is True, over
    assert self.first_path(amount_form="monthly_divisor", monthly_divisor=480, premium_percent=50) == ["premium_percent"]
    assert self.first_path(amount_form="sek_per_hour") == ["sek_per_hour"]
    assert self.first_path(amount_form="sek_per_hour", sek_per_hour=20, hourly_divisor=166) == ["hourly_divisor"]

  def test_requires_valid_from_and_orders_the_validity(self) -> None:
    without_from = {k: v for k, v in self.BASE.items() if k != "valid_from"}
    assert safe_parse(CreateShiftPremiumRuleSchema, {**without_from, "premium_percent": 50}).success is False
    assert self.first_path(premium_percent=50, valid_to="2025-03-31") == ["valid_to"]
    assert safe_parse(CreateShiftPremiumRuleSchema, {**self.BASE, "premium_percent": 50, "valid_to": "2025-04-01"}).success is True


@pytest.mark.asyncio
class TestUpdateShiftPremiumRule:
  async def test_returns_not_found_when_the_rule_is_missing(self, rules: Rules) -> None:
    foreign = await rules.store(await rules.foreign())
    for rule in (uuid4(), foreign):
      assert await rules.update(rule, {"name": "x"}) == {"ok": False, "code": "SHIFT_PREMIUM_RULE_NOT_FOUND"}

  async def test_checks_scope_on_the_merged_state(self, rules: Rules) -> None:
    await rules.assert_refused(await rules.store(), {"applies_to_all_employees": False}, "SHIFT_PREMIUM_RULE_SCOPE_INVALID")

  async def test_accepts_a_scope_narrowing_when_the_ids_are_supplied_and_owned(self, rules: Rules, monkeypatch: pytest.MonkeyPatch) -> None:
    writes: list[dict[str, Any]] = []
    original = module.update_returning

    async def recorded(session: AsyncSession, table: str, values: Any, filters: Any, **kwargs: Any) -> Any:
      writes.append(dict(values))
      return await original(session, table, values, filters, **kwargs)

    monkeypatch.setattr(module, "update_returning", recorded)
    rule, employee = await rules.store(), await rules.employee()
    patch = {"applies_to_all_employees": False, "applies_to_employee_ids": [employee]}
    result = await rules.update(rule, patch)
    assert result["ok"] is True
    assert (result["data"]["applies_to_all_employees"], result["data"]["applies_to_employee_ids"]) == (False, [employee])
    # Only the patched columns are written.
    assert writes == [patch]

  async def test_switches_the_form_and_clears_the_old_form_fields(self, rules: Rules) -> None:
    rule = await rules.store()
    result = await rules.update(rule, parse(UpdateShiftPremiumRuleSchema, {"amount_form": "sek_per_hour", "sek_per_hour": 27.59}))
    assert result["ok"] is True
    assert [result["data"][key] for key in AMOUNTS] == ["sek_per_hour", None, None, 27.59, None]

  async def test_refuses_the_field_of_another_form_without_switching(self, rules: Rules) -> None:
    refused = await rules.assert_refused(await rules.store(), {"monthly_divisor": 480}, "SHIFT_PREMIUM_RULE_FORM_INVALID")
    assert refused["details"]["field"] == "monthly_divisor"

  async def test_refuses_a_switch_that_leaves_the_new_form_without_its_field(self, rules: Rules) -> None:
    refused = await rules.assert_refused(await rules.store(), {"amount_form": "monthly_divisor"}, "SHIFT_PREMIUM_RULE_FORM_INVALID")
    assert refused["details"]["field"] == "monthly_divisor"

  async def test_checks_the_validity_order_against_the_stored_valid_from(self, rules: Rules) -> None:
    await rules.assert_refused(await rules.store(), {"valid_to": "2026-03-31"}, "SHIFT_PREMIUM_RULE_VALIDITY_INVALID")

  async def test_re_checks_the_named_employees_when_a_rule_turns_into_monthly_divisor(self, rules: Rules) -> None:
    hourly = await rules.employee("hourly")
    named = await rules.store(applies_to_all_employees=False, applies_to_employee_ids=[UUID(hourly)])
    refused = await rules.assert_refused(named, {"amount_form": "monthly_divisor", "monthly_divisor": 480}, "SHIFT_PREMIUM_RULE_HOURLY_EMPLOYEE")
    assert refused["details"] == {"hourly_employee_ids": [hourly]}


@pytest.mark.asyncio
class TestDeleteShiftPremiumRule:
  async def test_reports_an_unknown_id_instead_of_a_silent_no_op(self, rules: Rules) -> None:
    assert await rules.delete(uuid4()) == {"ok": False, "code": "SHIFT_PREMIUM_RULE_NOT_FOUND"}

  async def test_deletes_within_the_company(self, rules: Rules) -> None:
    mine, foreign = await rules.store(), await rules.store(await rules.foreign())
    assert await rules.delete(foreign) == {"ok": False, "code": "SHIFT_PREMIUM_RULE_NOT_FOUND"}
    assert await rules.delete(mine) == {"ok": True, "data": {"id": str(mine), "deleted": True, "deactivated": False}}
    assert await rules.count() == 0
    assert (await row(rules.session, "shift_premium_rules", foreign))["is_active"] is True

  async def test_switches_a_rule_off_when_a_payslip_line_derives_from_it(self, rules: Rules) -> None:
    rule = await rules.store()
    run = await insert_run(rules.session, rules.company, rules.user.id)
    payslip = await insert_run_employee(rules.session, rules.company, run, UUID(await rules.employee()))
    await insert_line_item(rules.session, rules.company, payslip, item_type="ob_weekend", source_premium_rule_id=rule, premium_basis="{}")
    assert await rules.delete(rule) == {"ok": True, "data": {"id": str(rule), "deleted": False, "deactivated": True}}
    assert (await row(rules.session, "shift_premium_rules", rule))["is_active"] is False
