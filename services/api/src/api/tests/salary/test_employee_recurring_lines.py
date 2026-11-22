"""Port of src/lib/salary/__tests__/employee-recurring-lines.test.ts (34 cases): the employee recurring-line commands
(payroll gap-closure 5). Employee ownership gate, the input rules that mirror the table CHECKs (amount sign per item
type, merged validity period, account format), öre rounding, dry-run previews that never write, and the
delete-or-deactivate outcome driven by the salary_line_items FK.

The TS queued Supabase results; here every case runs on real rows. A queued failure is a temp trigger raising that
SQLSTATE (refuse) or the table renamed away; the zero-row .single() (PGRST116) is a trigger skipping the write.
"Before touching the database" is asserted with the tables renamed away: the answer still comes back.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.accounts.ops import sqlstate
from api.common.api_schemas.salary import RECURRING_LINE_PERIOD_ORDER_MESSAGE
from api.models.user import User
from api.salary.employee_recurring_lines import (
  create_employee_recurring_line,
  delete_employee_recurring_line,
  list_employee_recurring_lines,
  update_employee_recurring_line,
)
from api.salary.recurring_lines import RECURRING_LINE_AMOUNT_SIGN_MESSAGE
from api.tests.salary.conftest import (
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
from sqlalchemy.ext.asyncio import AsyncSession

UNKNOWN = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

VALID_INPUT: dict[str, Any] = {
  "item_type": "gross_deduction_other",
  "description": "Förmånscykel bruttolöneavdrag",
  "amount": -670.17,
  "valid_from": "2026-01-01",
}


async def _line(session: AsyncSession, company: UUID, user: User, employee: UUID, **values: Any) -> UUID:
  return await insert_row(
    session,
    "employee_recurring_lines",
    {
      "employee_id": employee,
      "company_id": company,
      "user_id": user.id,
      "item_type": "gross_deduction_other",
      "description": "Förmånscykel bruttolöneavdrag",
      "amount": -670.17,
      "valid_from": date(2026, 1, 1),
      **values,
    },
  )


async def _stored(session: AsyncSession, company: UUID, user: User, **values: Any) -> tuple[UUID, UUID]:
  employee = await insert_employee(session, company, user.id)
  return employee, await _line(session, company, user, employee, **values)


async def _listed(session: AsyncSession, company: UUID, employee: UUID) -> list[dict[str, Any]]:
  return (await list_employee_recurring_lines(session, company_id=company, employee_id=str(employee)))["data"]


async def _lines(session: AsyncSession, employee: UUID) -> int:
  return await count(session, "SELECT count(*) FROM employee_recurring_lines WHERE employee_id = :e", e=employee)


async def _derived_line(session: AsyncSession, company: UUID, user: User, employee: UUID, line: UUID) -> None:
  run = await insert_run(session, company, user.id)
  sre = await insert_run_employee(session, company, run, employee)
  await insert_line_item(session, company, sre, item_type="gross_deduction_other", amount=-670.17, source_recurring_line_id=line)


@pytest.mark.asyncio
class TestListEmployeeRecurringLines:
  async def test_returns_employee_not_found_for_an_employee_outside_the_company(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "employee_recurring_lines")
    assert await list_employee_recurring_lines(session, company_id=company, employee_id=UNKNOWN) == {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}

  async def test_reports_an_employee_lookup_failure_as_internal_error_not_as_missing(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "employees")
    result = await list_employee_recurring_lines(session, company_id=company, employee_id=UNKNOWN)
    assert result["ok"] is False and result["code"] == "INTERNAL_ERROR"

  async def test_lists_every_line_scoped_by_company_when_no_active_filter_is_given(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, active = await _stored(session, company, user)
    inactive = await _line(session, company, user, employee, is_active=False, valid_from=date(2025, 1, 1))
    other = await insert_employee(session, company, user.id, personnummer="190101010008")
    await _line(session, company, user, other)
    result = await list_employee_recurring_lines(session, company_id=company, employee_id=str(employee))
    assert result["ok"] is True
    assert [r["id"] for r in result["data"]] == [str(active), str(inactive)]
    stored = result["data"][0]
    assert (stored["employee_id"], stored["company_id"], stored["user_id"]) == (str(employee), str(company), str(user.id))
    assert (stored["item_type"], stored["amount"], stored["account_number"], stored["valid_to"], stored["metadata"], stored["is_active"]) == (
      "gross_deduction_other",
      -670.17,
      None,
      None,
      {},
      True,
    )

  async def test_applies_the_is_active_filter_when_asked(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, _ = await _stored(session, company, user)
    inactive = await _line(session, company, user, employee, is_active=False)
    result = await list_employee_recurring_lines(session, company_id=company, employee_id=str(employee), is_active=False)
    assert [r["id"] for r in result["data"]] == [str(inactive)]


@pytest.mark.asyncio
class TestCreateEmployeeRecurringLine:
  async def _create(self, session: AsyncSession, company: Any, user: User, employee: Any, **values: Any) -> dict[str, Any]:
    dry_run = values.pop("dry_run", False)
    return await create_employee_recurring_line(
      session, company_id=company, employee_id=str(employee), user_id=user.id, body={**VALID_INPUT, **values}, dry_run=dry_run
    )

  async def test_rejects_a_non_negative_amount_before_touching_the_database(self, session: AsyncSession, user: User, company: UUID) -> None:
    await rename_table(session, "employees")
    assert await self._create(session, company, user, UNKNOWN, amount=670.17) == {
      "ok": False,
      "code": "VALIDATION_ERROR",
      "details": {"issues": [{"field": "amount", "message": RECURRING_LINE_AMOUNT_SIGN_MESSAGE}]},
    }

  async def test_rejects_valid_to_before_valid_from_with_the_shared_period_copy(self, session: AsyncSession, user: User, company: UUID) -> None:
    await rename_table(session, "employees")
    assert await self._create(session, company, user, UNKNOWN, valid_from="2026-06-01", valid_to="2026-05-31") == {
      "ok": False,
      "code": "VALIDATION_ERROR",
      "details": {"issues": [{"field": "valid_to", "message": RECURRING_LINE_PERIOD_ORDER_MESSAGE}]},
    }

  async def test_rejects_an_account_number_that_is_not_four_digits(self, session: AsyncSession, user: User, company: UUID) -> None:
    await rename_table(session, "employees")
    result = await self._create(session, company, user, UNKNOWN, account_number="73990")
    assert result["ok"] is False and result["code"] == "VALIDATION_ERROR"
    assert [i["field"] for i in result["details"]["issues"]] == ["account_number"]

  async def test_returns_employee_not_found_for_an_employee_outside_the_company(self, session: AsyncSession, user: User, company: UUID) -> None:
    await rename_table(session, "employee_recurring_lines")
    assert await self._create(session, company, user, UNKNOWN) == {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}

  async def test_inserts_the_row_with_tenancy_columns_ore_rounding_and_defaults(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    result = await self._create(session, company, user, employee, amount=-670.166)
    assert result["ok"] is True
    stored = await row(session, "employee_recurring_lines", result["data"]["id"])
    assert {
      k: stored[k]
      for k in (
        "employee_id",
        "company_id",
        "user_id",
        "item_type",
        "description",
        "amount",
        "account_number",
        "valid_from",
        "valid_to",
        "metadata",
        "is_active",
      )
    } == {
      "employee_id": employee,
      "company_id": company,
      "user_id": user.id,
      "item_type": "gross_deduction_other",
      "description": "Förmånscykel bruttolöneavdrag",
      "amount": Decimal("-670.17"),
      "account_number": None,
      "valid_from": date(2026, 1, 1),
      "valid_to": None,
      "metadata": {},
      "is_active": True,
    }
    assert result["data"] == (await _listed(session, company, employee))[0]

  async def test_returns_the_would_be_row_on_dry_run_without_inserting(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    await refuse(session, "employee_recurring_lines", when="BEFORE INSERT")
    result = await self._create(session, company, user, employee, valid_to="2026-12-31", account_number="7399", dry_run=True)
    assert result["ok"] is True
    assert result["data"]["id"] is None
    assert result["data"]["valid_to"] == "2026-12-31"
    assert result["data"]["account_number"] == "7399"
    assert await _lines(session, employee) == 0

  async def test_maps_a_check_violation_on_insert_to_validation_error_and_keeps_the_cause(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    await refuse(session, "employee_recurring_lines", when="BEFORE INSERT", message="violates check constraint", errcode="23514")
    result = await self._create(session, company, user, employee)
    assert {k: v for k, v in result.items() if k != "cause"} == {"ok": False, "code": "VALIDATION_ERROR", "details": {"pg_code": "23514"}}
    assert sqlstate(result["cause"]) == "23514"

  async def test_maps_an_rls_denial_on_insert_to_db_permission_denied(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    await refuse(session, "employee_recurring_lines", when="BEFORE INSERT", message="permission denied", errcode="42501")
    result = await self._create(session, company, user, employee)
    assert result["ok"] is False and result["code"] == "DB_PERMISSION_DENIED"

  async def test_reports_any_other_insert_failure_as_internal_error(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    await refuse(session, "employee_recurring_lines", when="BEFORE INSERT", message="connection failure", errcode="08006")
    result = await self._create(session, company, user, employee)
    assert result["ok"] is False and result["code"] == "INTERNAL_ERROR"


@pytest.mark.asyncio
class TestUpdateEmployeeRecurringLine:
  async def _update(self, session: AsyncSession, company: Any, employee: Any, line: Any, patch: dict[str, Any], dry_run: bool = False) -> dict[str, Any]:
    return await update_employee_recurring_line(session, company_id=company, employee_id=str(employee), line_id=str(line), patch=patch, dry_run=dry_run)

  async def test_returns_not_found_when_the_line_is_not_under_this_employee_and_company(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, line = await _stored(session, company, user)
    other = await insert_employee(session, company, user.id, personnummer="190101010008")
    expected = {"ok": False, "code": "NOT_FOUND", "details": {"resource": "employee_recurring_line", "employee_recurring_line_id": str(line)}}
    assert await self._update(session, company, other, line, {"amount": -700}) == expected
    assert (await self._update(session, uuid4(), employee, line, {"amount": -700}))["code"] == "NOT_FOUND"

  async def test_treats_a_pgrst116_on_the_fetch_as_not_found(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    result = await self._update(session, company, employee, uuid4(), {"amount": -700})
    assert result["ok"] is False and result["code"] == "NOT_FOUND"

  async def test_reports_a_transport_failure_on_the_fetch_as_internal_error_not_not_found(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, line = await _stored(session, company, user)
    await rename_table(session, "employee_recurring_lines")
    result = await self._update(session, company, employee, line, {"amount": -700})
    assert result["ok"] is False and result["code"] == "INTERNAL_ERROR"

  async def test_rejects_an_amount_whose_sign_contradicts_the_stored_item_type(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, line = await _stored(session, company, user)
    await refuse(session, "employee_recurring_lines", when="BEFORE UPDATE")
    assert await self._update(session, company, employee, line, {"amount": 700}) == {
      "ok": False,
      "code": "VALIDATION_ERROR",
      "details": {"issues": [{"field": "amount", "message": RECURRING_LINE_AMOUNT_SIGN_MESSAGE}]},
    }

  async def test_rejects_a_patched_valid_to_that_lands_before_the_stored_valid_from(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, line = await _stored(session, company, user, valid_from=date(2026, 6, 1))
    assert await self._update(session, company, employee, line, {"valid_to": "2026-05-31"}) == {
      "ok": False,
      "code": "VALIDATION_ERROR",
      "details": {"issues": [{"field": "valid_to", "message": RECURRING_LINE_PERIOD_ORDER_MESSAGE}]},
    }

  async def test_rejects_a_patched_valid_from_that_lands_after_the_stored_valid_to(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, line = await _stored(session, company, user, valid_to=date(2026, 3, 31))
    result = await self._update(session, company, employee, line, {"valid_from": "2026-04-01"})
    assert result["ok"] is False and result["code"] == "VALIDATION_ERROR"

  async def test_accepts_clearing_valid_to_on_a_row_whose_valid_from_is_set(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, line = await _stored(session, company, user, valid_to=date(2026, 3, 31))
    result = await self._update(session, company, employee, line, {"valid_to": None})
    assert result["ok"] is True
    assert (await row(session, "employee_recurring_lines", line))["valid_to"] is None

  async def test_writes_exactly_the_patchable_columns_with_the_amount_rounded_to_ore(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, line = await _stored(session, company, user)
    before = await row(session, "employee_recurring_lines", line)
    await self._update(
      session,
      company,
      employee,
      line,
      {
        "description": "Förmånscykel",
        "amount": -700.004,
        "account_number": "7399",
        "valid_from": "2026-02-01",
        "valid_to": "2026-12-31",
        "metadata": {"source": "test"},
        "is_active": False,
      },
    )
    after = await row(session, "employee_recurring_lines", line)
    changed = sorted(k for k in after if after[k] != before[k] and k != "updated_at")
    assert changed == ["account_number", "amount", "description", "is_active", "metadata", "valid_from", "valid_to"]
    assert after["amount"] == Decimal("-700.00")

  async def test_returns_the_stored_row_without_writing_when_the_patch_is_empty(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, line = await _stored(session, company, user)
    await refuse(session, "employee_recurring_lines", when="BEFORE UPDATE")
    assert await self._update(session, company, employee, line, {}) == {"ok": True, "data": (await _listed(session, company, employee))[0]}

  async def test_returns_the_merged_row_on_dry_run_without_writing(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, line = await _stored(session, company, user)
    await refuse(session, "employee_recurring_lines", when="BEFORE UPDATE")
    stored = (await _listed(session, company, employee))[0]
    result = await self._update(session, company, employee, line, {"amount": -700, "valid_to": "2026-12-31"}, dry_run=True)
    assert result == {"ok": True, "data": {**stored, "amount": -700, "valid_to": "2026-12-31"}}

  async def test_maps_a_pgrst116_on_the_write_to_not_found(self, session: AsyncSession, user: User, company: UUID) -> None:
    # The row vanished between the fetch and the update.
    employee, line = await _stored(session, company, user)
    await skip_writes(session, "employee_recurring_lines")
    result = await self._update(session, company, employee, line, {"amount": -700})
    assert result["ok"] is False and result["code"] == "NOT_FOUND"

  async def test_maps_a_check_violation_on_the_write_to_the_period_validation_error(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, line = await _stored(session, company, user)
    await refuse(session, "employee_recurring_lines", when="BEFORE UPDATE", message="violates check constraint", errcode="23514")
    result = await self._update(session, company, employee, line, {"valid_from": "2026-02-01"})
    assert result["ok"] is False and result["code"] == "VALIDATION_ERROR"
    assert result["details"]["issues"] == [{"field": "valid_to", "message": RECURRING_LINE_PERIOD_ORDER_MESSAGE}]

  async def test_returns_the_updated_row(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, line = await _stored(session, company, user)
    stored = (await _listed(session, company, employee))[0]
    result = await self._update(session, company, employee, line, {"amount": -700})
    assert result == {"ok": True, "data": {**stored, "amount": -700, "updated_at": result["data"]["updated_at"]}}


@pytest.mark.asyncio
class TestDeleteEmployeeRecurringLine:
  async def _delete(self, session: AsyncSession, company: Any, employee: Any, line: Any, dry_run: bool = False) -> dict[str, Any]:
    return await delete_employee_recurring_line(session, company_id=company, employee_id=str(employee), line_id=str(line), dry_run=dry_run)

  async def test_hard_deletes_a_line_no_run_has_derived_from(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, line = await _stored(session, company, user)
    # Scoped by company and employee: another company's id never matches.
    assert (await self._delete(session, uuid4(), employee, line))["code"] == "NOT_FOUND"
    assert await self._delete(session, company, employee, line) == {"ok": True, "data": {"id": str(line), "deleted": True}}
    assert await _lines(session, employee) == 0

  async def test_returns_not_found_when_the_filtered_delete_matches_nothing(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    result = await self._delete(session, company, employee, uuid4())
    assert result["ok"] is False and result["code"] == "NOT_FOUND"

  async def test_deactivates_instead_of_deleting_when_the_fk_refuses(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, line = await _stored(session, company, user)
    await _derived_line(session, company, user, employee, line)
    assert await self._delete(session, company, employee, line) == {"ok": True, "data": {"id": str(line), "deleted": False, "deactivated": True}}
    assert (await row(session, "employee_recurring_lines", line))["is_active"] is False

  async def test_reports_a_failed_deactivation_as_internal_error(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, line = await _stored(session, company, user)
    await _derived_line(session, company, user, employee, line)
    await refuse(session, "employee_recurring_lines", when="BEFORE UPDATE", message="connection failure", errcode="08006")
    result = await self._delete(session, company, employee, line)
    assert result["ok"] is False and result["code"] == "INTERNAL_ERROR"

  async def test_reports_any_other_delete_failure_as_internal_error_without_deactivating(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, line = await _stored(session, company, user)
    await refuse(session, "employee_recurring_lines", when="BEFORE DELETE", message="connection failure", errcode="08006")
    result = await self._delete(session, company, employee, line)
    assert result["ok"] is False and result["code"] == "INTERNAL_ERROR"
    assert (await row(session, "employee_recurring_lines", line))["is_active"] is True

  async def test_dry_run_previews_a_hard_delete_when_nothing_references_the_line(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, line = await _stored(session, company, user)
    await refuse(session, "employee_recurring_lines", when="BEFORE UPDATE OR DELETE")
    assert await self._delete(session, company, employee, line, dry_run=True) == {"ok": True, "data": {"id": str(line), "deleted": True}}
    assert await _lines(session, employee) == 1

  async def test_dry_run_previews_a_deactivation_when_a_run_has_derived_from_the_line(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, line = await _stored(session, company, user)
    await _derived_line(session, company, user, employee, line)
    await refuse(session, "employee_recurring_lines", when="BEFORE UPDATE OR DELETE")
    assert await self._delete(session, company, employee, line, dry_run=True) == {"ok": True, "data": {"id": str(line), "deleted": False, "deactivated": True}}
    assert (await row(session, "employee_recurring_lines", line))["is_active"] is True

  async def test_dry_run_returns_not_found_for_an_unknown_line(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    result = await self._delete(session, company, employee, uuid4(), dry_run=True)
    assert result["ok"] is False and result["code"] == "NOT_FOUND"
