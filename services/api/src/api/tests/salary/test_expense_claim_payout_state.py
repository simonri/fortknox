"""Port of src/lib/salary/__tests__/expense-claim-payout-state.test.ts (13 cases): which claims wait for a payout.

Real claims, runs and lines instead of queued results. "Reads nothing" is proven by renaming salary_line_items away.
The 100-ids-per-read case has no URL to overrun here: it checks that one long list with repeats is answered whole. The
one-row-array embed is PostgREST's wire shape and has no counterpart.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.salary.expense_claim_payout_state import (
  ExpenseClaimReadError,
  list_expense_claims_awaiting_payout,
  read_payslip_lines_for_claims,
  with_expense_claim_payout_state,
)
from api.tests.salary.conftest import insert_employee, insert_line_item, insert_row, insert_run, insert_run_employee
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def _claim(session: AsyncSession, company: UUID, user: User, employee: UUID | None, **values: Any) -> str:
  return str(
    await insert_row(
      session,
      "expense_claims",
      {
        "company_id": company,
        "user_id": user.id,
        "employee_id": employee,
        "claimant_name": "Anna Berg",
        "description": "Kabel",
        "expense_date": date.fromisoformat(values.pop("expense_date", "2026-06-01")),
        "amount_sek": 100,
        "expense_account": "5410",
        "liability_account": "2820",
        **values,
      },
    )
  )


async def _on_payslip(session: AsyncSession, company: UUID, user: User, employee: UUID, claim: str, status: str = "draft") -> tuple[str, dict[str, Any]]:
  """A payslip line that repays `claim`: its id and the run as the readers answer it."""
  run = await insert_run(session, company, user.id, period_year=2026, period_month=6, status=status)
  sre = await insert_run_employee(session, company, run, employee)
  line = await insert_line_item(session, company, sre, item_type="expense_reimbursement", amount=100, source_expense_claim_id=UUID(claim))
  return str(line), {"salary_run_id": str(run), "status": status, "period_year": 2026, "period_month": 6, "payment_date": "2026-06-25"}


async def _hide(session: AsyncSession, table: str) -> None:
  await session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_gone"))


@pytest.mark.asyncio
class TestReadPayslipLinesForClaims:
  async def test_answers_the_salary_run_of_each_claim_on_a_payslip_and_nothing_for_the_others(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    a = await _claim(session, company, user, employee)
    b = await _claim(session, company, user, employee)
    line, run = await _on_payslip(session, company, user, employee, a)

    assert await read_payslip_lines_for_claims(session, company, [a, b]) == {a: {"line_id": line, "salary_run": run}}
    # Scoped to the company.
    assert await read_payslip_lines_for_claims(session, uuid4(), [a, b]) == {}

  async def test_counts_a_line_as_scheduled_even_when_its_run_row_could_not_be_read(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    a = await _claim(session, company, user, employee)
    line, _ = await _on_payslip(session, company, user, employee, a)
    await session.execute(text("ALTER TABLE salary_runs RENAME TO salary_runs_gone"))
    await session.execute(text("CREATE TEMP TABLE salary_runs (LIKE salary_runs_gone) ON COMMIT DROP"))

    assert await read_payslip_lines_for_claims(session, company, [a]) == {a: {"line_id": line, "salary_run": None}}

  async def test_answers_a_long_list_with_repeats_whole(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    first = await _claim(session, company, user, employee)
    last = await _claim(session, company, user, employee)
    run = await insert_run(session, company, user.id)
    sre = await insert_run_employee(session, company, run, employee)
    for claim in (first, last):
      await insert_line_item(session, company, sre, item_type="expense_reimbursement", amount=100, source_expense_claim_id=UUID(claim))

    lines = await read_payslip_lines_for_claims(session, company, [first, *(str(uuid4()) for _ in range(248)), last, first])
    assert set(lines) == {first, last}

  async def test_reads_nothing_for_no_ids(self, session: AsyncSession, company: UUID) -> None:
    await _hide(session, "salary_line_items")
    assert await read_payslip_lines_for_claims(session, company, []) == {}

  async def test_throws_when_the_read_fails(self, session: AsyncSession, company: UUID) -> None:
    # A missing answer must never read as "on no payslip".
    await _hide(session, "salary_line_items")
    with pytest.raises(ExpenseClaimReadError, match='relation "salary_line_items" does not exist'):
      await read_payslip_lines_for_claims(session, company, [str(uuid4())])


@pytest.mark.asyncio
class TestWithExpenseClaimPayoutState:
  async def test_a_registered_claim_on_no_payslip_waits_and_one_on_a_draft_run_names_the_run(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    open_claim = await _claim(session, company, user, employee)
    scheduled = await _claim(session, company, user, employee)
    # On a payslip too, yet not looked up: a paid claim waits for nothing.
    paid = await _claim(session, company, user, employee)
    _, run = await _on_payslip(session, company, user, employee, scheduled)
    sre = (await session.execute(text("SELECT id FROM salary_run_employees WHERE salary_run_id = :r"), {"r": UUID(run["salary_run_id"])})).scalar_one()
    await insert_line_item(session, company, sre, item_type="expense_reimbursement", amount=100, source_expense_claim_id=UUID(paid))

    claims = [{"id": open_claim, "status": "registered"}, {"id": scheduled, "status": "registered"}, {"id": paid, "status": "paid"}]
    assert await with_expense_claim_payout_state(session, company, claims) == [
      {"id": open_claim, "status": "registered", "awaits_payout": True, "salary_run": None},
      {"id": scheduled, "status": "registered", "awaits_payout": False, "salary_run": run},
      {"id": paid, "status": "paid", "awaits_payout": False, "salary_run": None},
    ]

  @pytest.mark.parametrize("status", ["review", "approved", "paid", "booked"])
  async def test_a_registered_claim_on_a_later_run_is_still_not_offered(self, session: AsyncSession, user: User, company: UUID, status: str) -> None:
    employee = await insert_employee(session, company, user.id)
    claim = await _claim(session, company, user, employee)
    _, run = await _on_payslip(session, company, user, employee, claim, status)
    [state] = await with_expense_claim_payout_state(session, company, [{"id": claim, "status": "registered"}])
    assert (state["awaits_payout"], state["salary_run"]) == (False, run)

  async def test_reads_no_payslip_lines_when_no_claim_is_registered(self, session: AsyncSession, company: UUID) -> None:
    await _hide(session, "salary_line_items")
    paid = {"id": str(uuid4()), "status": "paid"}
    assert await with_expense_claim_payout_state(session, company, [paid]) == [{**paid, "awaits_payout": False, "salary_run": None}]


@pytest.mark.asyncio
class TestListExpenseClaimsAwaitingPayout:
  async def test_lists_the_registered_claims_of_the_company_less_the_ones_on_a_payslip(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    owner = await _claim(session, company, user, None, expense_date="2026-06-04", liability_account="2893")
    b = await _claim(session, company, user, employee, expense_date="2026-06-03")
    a = await _claim(session, company, user, employee)
    await _on_payslip(session, company, user, employee, a)

    claims = await list_expense_claims_awaiting_payout(session, company)
    assert [c["id"] for c in claims] == [b, owner]
    assert claims[1] == {
      "id": owner,
      "employee_id": None,
      "claimant_name": "Anna Berg",
      "description": "Kabel",
      "expense_date": "2026-06-04",
      "amount_sek": 100,
      "liability_account": "2893",
    }
    assert await list_expense_claims_awaiting_payout(session, uuid4()) == []

  async def test_narrows_to_one_employee_when_asked(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    a = await _claim(session, company, user, employee)
    await _claim(session, company, user, None)
    assert [c["id"] for c in await list_expense_claims_awaiting_payout(session, company, employee_id=str(employee))] == [a]

  async def test_reads_no_payslip_lines_when_nothing_is_registered(self, session: AsyncSession, company: UUID) -> None:
    await _hide(session, "salary_line_items")
    assert await list_expense_claims_awaiting_payout(session, company) == []

  async def test_throws_when_the_claims_cannot_be_read(self, session: AsyncSession, company: UUID) -> None:
    await _hide(session, "expense_claims")
    with pytest.raises(ExpenseClaimReadError, match='relation "expense_claims" does not exist'):
      await list_expense_claims_awaiting_payout(session, company)
