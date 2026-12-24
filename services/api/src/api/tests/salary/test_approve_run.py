"""Port of src/lib/salary/__tests__/approve-run.test.ts (15 cases): the approval rules every door applies
(validate_run_for_approval) and the review to approved step the dashboard route and the v1 verb share
(approve_reviewed_salary_run), here on real rows."""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.models.user import User
from api.salary.approve_run import ApproveRunResult, RunApprovalVerdict, approve_reviewed_salary_run, validate_run_for_approval
from api.tests.salary.conftest import count, insert_employee, insert_run, insert_run_employee, skip_writes
from api.tests.salary.conftest import row as stored_row
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession

NOT_CALCULATED = "Anna Svensson: Beräkning saknas, kör beräkning först"
NO_EMAIL = "Anna Svensson: E-post saknas, lönebesked kan inte skickas"
NO_BANK: dict[str, Any] = {"clearing_number": None, "bank_account_number": None}


def row(employee: dict[str, Any] | None = None, **overrides: Any) -> dict[str, Any]:
  return {
    "employee_id": "e1",
    "calculation_breakdown": {"steps": []},
    "net_salary": 23000,
    "tax_withheld": 7000,
    "tax_withheld_override": None,
    "employee": {
      "first_name": "Anna",
      "last_name": "Svensson",
      "clearing_number": "8327",
      "bank_account_number": "123456789",
      "email": "anna@example.se",
      "f_skatt_status": "a_skatt",
      **(employee or {}),
    },
    **overrides,
  }


class TestValidateRunForApproval:
  def test_passes_a_calculated_roster_with_payable_bank_details_and_email(self) -> None:
    assert validate_run_for_approval([row()]) == RunApprovalVerdict()

  def test_blocks_a_roster_row_without_a_calculation_by_name(self) -> None:
    verdict = validate_run_for_approval([row(calculation_breakdown=None)])
    assert (verdict.uncalculated, verdict.blocking) == (["Anna Svensson"], [NOT_CALCULATED])

  def test_names_a_row_whose_employee_is_gone_by_its_employee_id_and_still_blocks_it(self) -> None:
    assert validate_run_for_approval([{**row(calculation_breakdown=None), "employee": None}]).uncalculated == ["e1"]

  def test_asks_for_bank_details_only_for_an_employee_with_a_payout(self) -> None:
    no_payout = row({"first_name": "Nils", "last_name": "Noll", **NO_BANK}, employee_id="e2", net_salary=0, tax_withheld=0)
    verdict = validate_run_for_approval([row(NO_BANK), no_payout])
    assert len(verdict.bank_details) == 1
    assert verdict.bank_details[0].startswith("Anna Svensson:")
    assert verdict.blocking == []

  def test_counts_a_tax_override_into_the_payout_that_needs_an_account(self) -> None:
    # Net 0 as calculated, but 500 kr less tax withheld by override: 500 kr goes to the bank.
    assert len(validate_run_for_approval([row(NO_BANK, net_salary=0, tax_withheld=500, tax_withheld_override=0)]).bank_details) == 1

  def test_warns_about_f_skatt_not_verified_and_a_missing_email(self) -> None:
    verdict = validate_run_for_approval([row({"f_skatt_status": "not_verified", "email": None})])
    assert verdict.warnings == ["Anna Svensson: F-skatt ej verifierad: 30% skatteavdrag och fulla avgifter tillämpas (f-skatt.md)", NO_EMAIL]
    assert verdict.blocking == []

  def test_blocks_a_draft_that_was_never_calculated_even_with_an_empty_roster(self) -> None:
    verdict = validate_run_for_approval([], {"status": "draft", "calculation_params": None})
    assert verdict.blocking == ["Lönekörningen är inte beräknad: beräkna den först."]

  def test_leaves_a_run_past_draft_to_the_row_rule(self) -> None:
    assert validate_run_for_approval([], {"status": "review", "calculation_params": None}).blocking == []


@pytest.mark.asyncio
class TestApproveReviewedSalaryRun:
  async def make(self, session: AsyncSession, company: UUID, user: User, *, calculated: bool = True, status: str = "review", **employee: Any) -> UUID:
    card = {"last_name": "Svensson", "clearing_number": "8327", "bank_account_number": "123456789", "email": "anna@example.se", **employee}
    run_id = await insert_run(session, company, user.id, status=status)
    employee_id = await insert_employee(session, company, user.id, f_skatt_status="a_skatt", **card)
    breakdown = json.dumps({"steps": []}) if calculated else None
    await insert_run_employee(session, company, run_id, employee_id, net_salary=23000, tax_withheld=7000, calculation_breakdown=breakdown)
    return run_id

  async def approve(self, session: AsyncSession, company: UUID, user: User, run_id: UUID, **options: Any) -> ApproveRunResult:
    return await approve_reviewed_salary_run(
      session, company_id=company, user_id=user.id, salary_run_id=str(run_id), log=structlog.get_logger("test"), **options
    )

  async def unwritten(self, session: AsyncSession, run_id: UUID, emitted: list[dict[str, Any]]) -> bool:
    return (await stored_row(session, "salary_runs", run_id))["status"] == "review" and emitted == []

  async def test_answers_not_found_for_a_run_outside_the_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    other = await self.make(session, await make_company(session, user), user)
    for run_id in (other, uuid4()):
      assert await self.approve(session, company, user, run_id) == ApproveRunResult(ok=False, code="SALARY_RUN_NOT_FOUND")

  async def test_answers_not_review_with_the_current_status(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await self.approve(session, company, user, await self.make(session, company, user, status="draft"))
    assert result == ApproveRunResult(ok=False, code="SALARY_RUN_APPROVE_NOT_REVIEW", details={"current_status": "draft"})

  async def test_refuses_a_blocking_problem_even_when_forced_and_writes_nothing(
    self, session: AsyncSession, company: UUID, user: User, emitted: list[dict[str, Any]]
  ) -> None:
    run_id = await self.make(session, company, user, calculated=False)
    result = await self.approve(session, company, user, run_id, force=True)
    assert (result.ok, result.code) == (False, "SALARY_APPROVE_BLOCKED")
    assert result.verdict is not None
    assert result.verdict.blocking == [NOT_CALCULATED]
    assert await self.unwritten(session, run_id, emitted)

  async def test_refuses_missing_bank_details_unless_forced(self, session: AsyncSession, company: UUID, user: User, emitted: list[dict[str, Any]]) -> None:
    run_id = await self.make(session, company, user, **NO_BANK)
    result = await self.approve(session, company, user, run_id)
    assert (result.ok, result.code) == (False, "SALARY_APPROVE_BANK_DETAILS_MISSING")
    assert await self.unwritten(session, run_id, emitted)

  async def test_approves_when_forced_past_bank_details_keeping_them_on_the_warnings(
    self, session: AsyncSession, company: UUID, user: User, emitted: list[dict[str, Any]]
  ) -> None:
    run_id = await self.make(session, company, user, **NO_BANK, email=None)
    result = await self.approve(session, company, user, run_id, force=True, columns="id, status")
    assert result.ok
    assert result.run == {"id": str(run_id), "status": "approved"}
    assert result.warnings[0].startswith("Anna Svensson:")
    assert NO_EMAIL in result.warnings
    stored = await stored_row(session, "salary_runs", run_id)
    assert (stored["status"], stored["approved_by"]) == ("approved", user.id)
    # The payslip's Ackumulerat came up to date with the approval (ytd.py).
    assert await count(session, "SELECT count(*) FROM salary_run_employees WHERE salary_run_id = :r AND ytd_net = 23000", r=run_id) == 1
    ids = {"salaryRunId": str(run_id), "approvedBy": str(user.id), "userId": str(user.id), "companyId": str(company)}
    assert emitted == [{"type": "salary_run.approved", "payload": ids}]

  async def test_validates_without_writing_on_a_dry_run(self, session: AsyncSession, company: UUID, user: User, emitted: list[dict[str, Any]]) -> None:
    run_id = await self.make(session, company, user)
    assert await self.approve(session, company, user, run_id, dry_run=True) == ApproveRunResult(ok=True, verdict=RunApprovalVerdict())
    assert await self.unwritten(session, run_id, emitted)

  async def test_answers_not_review_when_a_concurrent_approval_won_and_emits_nothing(
    self, session: AsyncSession, company: UUID, user: User, emitted: list[dict[str, Any]]
  ) -> None:
    run_id = await self.make(session, company, user)
    await skip_writes(session, "salary_runs")
    result = await self.approve(session, company, user, run_id)
    assert result == ApproveRunResult(ok=False, code="SALARY_RUN_APPROVE_NOT_REVIEW", details={"reason": "race"})
    assert emitted == []
