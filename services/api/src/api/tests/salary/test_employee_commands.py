"""employee-commands.ts: the create_employee / update_employee commands every door runs. These cases pin each branch
against the migrated database: the encrypted-pair contract, the writable-column filter, the EF owner rule, the bank
and jämkning gates, the duplicate personnummer, the immutable identity, the merged-state rules and the CHECK
constraint mapped back to the validator's sentence.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.salary.employee_commands import create_employee, update_employee
from api.salary.employment_rules import EF_OWNER_EMPLOYMENT_ERROR
from api.salary.jamkning_rules import JAMKNING_END_REQUIRED, JAMKNING_START_REQUIRED
from api.salary.personnummer import encrypt_personnummer, mask_personnummer
from api.tests.salary.conftest import count, insert_employee, insert_line_item, insert_run, insert_run_employee, refuse, row
from api.tests.salary.test_employee_route import legacy_employee
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession

PNR = "199001011239"


def _issue(field: str, message: str) -> dict[str, Any]:
  return {"field": field, "message": message, "issues": [{"field": field, "message": message}]}


def _input(**values: Any) -> dict[str, Any]:
  return {
    "personnummer_encrypted": encrypt_personnummer(PNR),
    "personnummer_last4": PNR[-4:],
    "first_name": "Anna",
    "last_name": "Andersson",
    "employment_start": "2026-01-01",
    **values,
  }


@pytest.mark.asyncio
class TestCreateEmployee:
  async def test_creates_the_row_from_the_encrypted_pair_and_answers_the_masked_summary(self, session: AsyncSession, user: User, company: UUID) -> None:
    result = await create_employee(session, company_id=company, user_id=user.id, staged=_input(monthly_salary=35000, user_id=str(uuid4()), is_active=False))

    assert result["ok"] is True
    data = result["data"]
    assert "personnummer" not in data["row"] and "personnummer_last4" not in data["row"]
    assert {k: v for k, v in data.items() if k != "row"} == {
      "employee_id": data["employee_id"],
      "first_name": "Anna",
      "last_name": "Andersson",
      "personnummer_masked": mask_personnummer(PNR),
      "is_active": True,
    }
    stored = await row(session, "employees", data["employee_id"])
    # Keys outside the writable set (user_id, is_active) are ignored; employment_type defaults to 'employee'.
    assert stored["user_id"] == user.id and stored["is_active"] is True
    assert stored["employment_type"] == "employee" and stored["personnummer_last4"] == "1239" and float(stored["monthly_salary"]) == 35000

  async def test_refuses_input_without_the_encrypted_pair(self, session: AsyncSession, user: User, company: UUID) -> None:
    result = await create_employee(session, company_id=company, user_id=user.id, staged=_input(personnummer_encrypted=""))
    assert result == {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": "personnummer_encrypted"}}

  async def test_requires_first_name_last_name_and_employment_start(self, session: AsyncSession, user: User, company: UUID) -> None:
    result = await create_employee(session, company_id=company, user_id=user.id, staged=_input(employment_start=None))
    assert result == {"ok": False, "code": "VALIDATION_ERROR", "details": {"message": "first_name, last_name and employment_start are required"}}

  async def test_refuses_an_owner_on_an_enskild_firma(self, session: AsyncSession, user: User) -> None:
    ef = await make_company(session, user, entity_type="enskild_firma")
    result = await create_employee(session, company_id=ef, user_id=user.id, staged=_input(employment_type="company_owner"))
    assert result == {"ok": False, "code": "VALIDATION_ERROR", "details": _issue("employment_type", EF_OWNER_EMPLOYMENT_ERROR)}
    assert await count(session, "SELECT count(*) FROM employees WHERE company_id = :c", c=ef) == 0

  async def test_refuses_an_invalid_bank_account_with_every_issue(self, session: AsyncSession, user: User, company: UUID) -> None:
    result = await create_employee(session, company_id=company, user_id=user.id, staged=_input(clearing_number="12", bank_account_number="1"))
    assert result["ok"] is False and result["code"] == "VALIDATION_ERROR"
    assert {i["field"] for i in result["details"]["issues"]} <= {"clearing_number", "bank_account_number"}
    assert result["details"]["issues"]

  async def test_never_stores_an_incomplete_jamkning_beslut(self, session: AsyncSession, user: User, company: UUID) -> None:
    result = await create_employee(session, company_id=company, user_id=user.id, staged=_input(jamkning_percentage=20, jamkning_valid_from="2026-01-01"))
    assert result == {"ok": False, "code": "VALIDATION_ERROR", "details": _issue("jamkning_valid_to", JAMKNING_END_REQUIRED)}

  async def test_answers_a_duplicate_personnummer(self, session: AsyncSession, user: User, company: UUID) -> None:
    pair = _input()
    assert (await create_employee(session, company_id=company, user_id=user.id, staged=pair))["ok"] is True
    assert await create_employee(session, company_id=company, user_id=user.id, staged=pair) == {
      "ok": False,
      "code": "EMPLOYEE_DUPLICATE_PERSONNUMMER",
      "details": {"field": "personnummer"},
    }

  async def test_hands_another_refusal_back_as_internal_error(self, session: AsyncSession, user: User, company: UUID) -> None:
    await refuse(session, "employees", when="BEFORE INSERT", message="boom")
    result = await create_employee(session, company_id=company, user_id=user.id, staged=_input())
    assert (result["ok"], result["code"], result["details"]) == (False, "INTERNAL_ERROR", {"message": "boom"})
    assert result["cause"] is not None


@pytest.mark.asyncio
class TestUpdateEmployee:
  async def test_updates_the_writable_fields_and_answers_the_masked_summary(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id, personnummer=PNR, monthly_salary=30000, tax_table_number=33)

    result = await update_employee(
      session, company_id=company, employee_id=str(employee), patch={"first_name": "Berit", "monthly_salary": 32000, "is_active": False, "user_id": "x"}
    )

    assert result["ok"] is True
    data = result["data"]
    summary = ("employee_id", "first_name", "last_name", "personnummer_masked", "is_active")
    assert tuple(data[k] for k in summary) == (str(employee), "Berit", "Andersson", mask_personnummer(PNR), False)
    # Keys outside the writable set (user_id) are ignored.
    assert data["changes"] == {"first_name": "Berit", "monthly_salary": 32000, "is_active": False}
    assert (data["previous"]["first_name"], data["row"]["first_name"]) == ("Anna", "Berit")
    assert float((await row(session, "employees", employee))["monthly_salary"]) == 32000

  async def test_keeps_the_identity_immutable(self, session: AsyncSession, user: User, company: UUID) -> None:
    for key in ("personnummer", "personnummer_encrypted"):
      assert await update_employee(session, company_id=company, employee_id=str(uuid4()), patch={key: "x"}) == {
        "ok": False,
        "code": "VALIDATION_ERROR",
        "details": {"field": "personnummer", "message": "Identity is immutable post-create."},
      }

  async def test_answers_a_patch_with_nothing_writable_with_the_row_as_it_is(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id, monthly_salary=30000, tax_table_number=33)
    await refuse(session, "employees", when="BEFORE UPDATE", message="boom")
    result = await update_employee(session, company_id=company, employee_id=str(employee), patch={"user_id": "x"})
    assert result["ok"] is True
    assert result["data"]["changes"] == {}
    assert result["data"]["row"] == result["data"]["previous"]

  async def test_a_corrected_monthly_salary_reaches_the_draft_runs_that_hold_the_old_one(self, session: AsyncSession, user: User, company: UUID) -> None:
    """crm#1337: a draft row with a figure typed for that month, and a run past draft, keep theirs."""
    employee = await insert_employee(session, company, user.id, monthly_salary=30000, tax_table_number=33)
    rows = {}
    for month, status, salary in ((7, "draft", 30000), (8, "draft", 25000), (6, "booked", 30000)):
      run = await insert_run(session, company, user.id, period_month=month, status=status)
      rows[month] = await insert_run_employee(session, company, run, employee, monthly_salary=salary)
    base = await insert_line_item(session, company, rows[7], item_type="monthly_salary", amount=30000)
    result = await update_employee(session, company_id=company, employee_id=str(employee), patch={"monthly_salary": 32000})
    assert result["ok"] is True
    assert {m: float((await row(session, "salary_run_employees", r))["monthly_salary"]) for m, r in rows.items()} == {7: 32000, 8: 25000, 6: 30000}
    assert float((await row(session, "salary_line_items", base))["amount"]) == 32000

  async def test_answers_employee_not_found_outside_the_company(self, session: AsyncSession, user: User, company: UUID) -> None:
    other = await make_company(session, user, active=False)
    foreign = await insert_employee(session, other, user.id)
    assert await update_employee(session, company_id=company, employee_id=str(foreign), patch={"first_name": "X"}) == {
      "ok": False,
      "code": "EMPLOYEE_NOT_FOUND",
    }

  async def test_applies_the_merged_state_rules(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id, salary_type="monthly", monthly_salary=30000, tax_table_number=33)
    result = await update_employee(session, company_id=company, employee_id=str(employee), patch={"monthly_salary": None})
    assert result["ok"] is False and result["code"] == "VALIDATION_ERROR"
    assert result["details"]["issues"] == [{"field": "monthly_salary", "message": result["details"]["message"]}]

  async def test_refuses_owner_employment_on_an_enskild_firma(self, session: AsyncSession, user: User) -> None:
    ef = await make_company(session, user, entity_type="enskild_firma")
    employee = await insert_employee(session, ef, user.id, monthly_salary=30000, tax_table_number=33)
    assert await update_employee(session, company_id=ef, employee_id=str(employee), patch={"employment_type": "board_member"}) == {
      "ok": False,
      "code": "VALIDATION_ERROR",
      "details": _issue("employment_type", EF_OWNER_EMPLOYMENT_ERROR),
    }

  async def test_maps_the_jamkning_check_refusal_of_a_legacy_row_to_the_validator_sentence(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await legacy_employee(session, company, user, jamkning_percentage=20)
    result = await update_employee(session, company_id=company, employee_id=str(employee), patch={"first_name": "Berit"})
    assert result == {"ok": False, "code": "VALIDATION_ERROR", "details": _issue("jamkning_valid_from", JAMKNING_START_REQUIRED)}
