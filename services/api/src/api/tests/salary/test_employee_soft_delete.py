"""Port of src/lib/salary/__tests__/employee-soft-delete.test.ts (8 cases): the soft delete behind the
dashboard and v1 DELETE /employees/{id} and gnubok_delete_employee. The row is never removed (BFL 7 kap), deactivating an inactive
employee writes nothing, a dry run writes nothing, and every query is scoped to the company.

The TS asserted the mock's call chain; here the same scenarios run on real rows: the employee row's state after the
call, another company's employee untouched, a failed read as the table renamed away, a refused update as a trigger
raising the CHECK's SQLSTATE.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.accounts.ops import sqlstate
from api.models.user import User
from api.salary.employee_soft_delete import soft_delete_employee
from api.salary.jamkning_rules import JAMKNING_END_REQUIRED
from api.tests.salary.conftest import count, insert_employee, refuse, rename_table, row
from api.tests.salary.test_employee_route import legacy_employee
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession


def _summary(employee_id: UUID, *, is_active: bool) -> dict[str, Any]:
  return {"id": str(employee_id), "first_name": "Anna", "last_name": "Andersson", "is_active": is_active}


@pytest.mark.asyncio
class TestSoftDeleteEmployee:
  async def test_sets_is_active_false_on_an_active_employee_scoped_to_the_company_and_never_deletes_the_row(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    employee = await insert_employee(session, company, user.id)
    # The same id is never matched in another company (both the read and the write filter on company and id).
    other_company = await make_company(session, user)
    foreign = await insert_employee(session, other_company, user.id)

    result = await soft_delete_employee(session, company_id=company, employee_id=str(employee))

    assert result == {"ok": True, "data": {"committed": True, "employee": _summary(employee, is_active=True), "changed": True}}
    assert (await row(session, "employees", employee))["is_active"] is False
    assert await count(session, "SELECT count(*) FROM employees WHERE id = :id", id=employee) == 1
    assert (await row(session, "employees", foreign))["is_active"] is True
    assert await soft_delete_employee(session, company_id=company, employee_id=str(foreign)) == {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}

  async def test_writes_nothing_for_an_employee_who_is_already_inactive(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id, is_active=False)
    await refuse(session, "employees", when="BEFORE UPDATE")

    result = await soft_delete_employee(session, company_id=company, employee_id=str(employee))

    assert result == {"ok": True, "data": {"committed": True, "employee": _summary(employee, is_active=False), "changed": False}}

  async def test_answers_employee_not_found_for_an_id_that_is_not_in_the_company_without_writing(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await refuse(session, "employees", when="BEFORE UPDATE")
    assert await soft_delete_employee(session, company_id=company, employee_id=str(uuid4())) == {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}

  async def test_dry_run_returns_the_employee_as_read_and_writes_nothing_active_or_not(self, session: AsyncSession, user: User, company: UUID) -> None:
    active = await insert_employee(session, company, user.id)
    inactive = await insert_employee(session, company, user.id, personnummer="190101010008", is_active=False)
    await refuse(session, "employees", when="BEFORE UPDATE")

    assert await soft_delete_employee(session, company_id=company, employee_id=str(active), dry_run=True) == {
      "ok": True,
      "data": {"committed": False, "employee": _summary(active, is_active=True)},
    }
    assert await soft_delete_employee(session, company_id=company, employee_id=str(inactive), dry_run=True) == {
      "ok": True,
      "data": {"committed": False, "employee": _summary(inactive, is_active=False)},
    }
    assert (await row(session, "employees", active))["is_active"] is True

  async def test_dry_run_still_answers_employee_not_found(self, session: AsyncSession, user: User, company: UUID) -> None:
    assert await soft_delete_employee(session, company_id=company, employee_id=str(uuid4()), dry_run=True) == {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}

  async def test_hands_a_failed_read_to_the_caller_as_the_raw_database_error_never_as_not_found(self, session: AsyncSession, user: User, company: UUID) -> None:
    await rename_table(session, "employees")

    result = await soft_delete_employee(session, company_id=company, employee_id=str(uuid4()))

    assert result["ok"] is False and result["code"] == "INTERNAL_ERROR"
    assert sqlstate(result["cause"]) == "42P01"

  async def test_hands_a_refused_update_to_the_caller_as_the_raw_database_error(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    await refuse(session, "employees", when="BEFORE UPDATE", message='new row violates check constraint "employees_tax_column_check"', errcode="23514")

    result = await soft_delete_employee(session, company_id=company, employee_id=str(employee))

    assert result["ok"] is False and result["code"] == "INTERNAL_ERROR"
    assert sqlstate(result["cause"]) == "23514"
    assert (await row(session, "employees", employee))["is_active"] is True

  async def test_answers_a_legacy_incomplete_jamkning_beslut_with_what_to_complete_not_a_database_error(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # #2697. Stored before #2240: a percentage and a start date, no end date. The NOT VALID check refuses ANY update of
    # the row, the deactivation too.
    employee = await legacy_employee(session, company, user, jamkning_percentage=30, jamkning_valid_from=date(2025, 9, 29), jamkning_valid_to=None)

    result = await soft_delete_employee(session, company_id=company, employee_id=str(employee))

    assert result == {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": "jamkning_valid_to", "message": JAMKNING_END_REQUIRED}}
    assert (await row(session, "employees", employee))["is_active"] is True
