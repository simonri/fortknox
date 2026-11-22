"""Port of src/lib/salary/__tests__/expense-claim-lines.test.ts (15 cases): utlägg on the payslip (#2331).

The TS queued Supabase results; here the claims, runs and lines are real rows. A racing insert that hits the partial
unique index is a trigger raising 23505. settle_expense_claims_via_salary_run is purchasing's RPC (a PortStub until
purchasing lands); the TS mocked the rpc call, so the RPC is replaced here by a fake recording its arguments.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.expenses import service as expenses
from api.models.user import User
from api.salary.expense_claim_lines import (
  add_open_expense_claims_to_payslip,
  assert_linked_expense_claims_open,
  find_payslip_line_for_claim,
  list_open_expense_claims_for_employee,
  roster_has_linked_expense_claims,
  settle_expense_claims_for_booked_run,
)
from api.tests.salary.conftest import count, insert_employee, insert_line_item, insert_row, insert_run, insert_run_employee, refuse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


async def _claim(session: AsyncSession, company: UUID, user: User, employee: UUID, **values: Any) -> UUID:
  return await insert_row(
    session,
    "expense_claims",
    {
      "company_id": company,
      "user_id": user.id,
      "employee_id": employee,
      "claimant_name": "Anna Andersson",
      "description": values.pop("description", "Kabel"),
      "expense_date": date.fromisoformat(values.pop("expense_date", "2026-06-01")),
      "amount_sek": values.pop("amount_sek", 250.5),
      "expense_account": "5410",
      "liability_account": "2820",
      **values,
    },
  )


async def _draft_with_employee(session: AsyncSession, company: UUID, user: User, status: str = "draft") -> tuple[UUID, UUID, UUID]:
  run = await insert_run(session, company, user.id, period_month=6, status=status)
  employee = await insert_employee(session, company, user.id)
  sre = await insert_run_employee(session, company, run, employee)
  return run, employee, sre


@pytest.mark.asyncio
class TestListOpenExpenseClaimsForEmployee:
  async def test_returns_the_registered_claims_not_yet_on_a_payslip_line_amounts_as_numbers(self, session: AsyncSession, user: User, company: UUID) -> None:
    run, employee, sre = await _draft_with_employee(session, company, user)
    scheduled = await _claim(session, company, user, employee, amount_sek=Decimal("250.50"))
    open_claim = await _claim(session, company, user, employee, description="Tåg", expense_date="2026-06-03", amount_sek=1196)
    # The first claim is already scheduled on another draft.
    await insert_line_item(session, company, sre, item_type="expense_reimbursement", amount=250.5, source_expense_claim_id=scheduled)

    assert await list_open_expense_claims_for_employee(session, company, str(employee)) == [
      {"id": str(open_claim), "description": "Tåg", "expense_date": "2026-06-03", "amount_sek": 1196, "liability_account": "2820"}
    ]

  async def test_does_not_look_for_scheduled_lines_when_the_employee_has_no_registered_claims(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    # No query reaches salary_line_items: with the table gone, the empty answer still comes back.
    await session.execute(text("ALTER TABLE salary_line_items RENAME TO salary_line_items_gone"))
    assert await list_open_expense_claims_for_employee(session, company, str(employee)) == []


@pytest.mark.asyncio
class TestAddOpenExpenseClaimsToPayslip:
  async def test_refuses_once_the_run_has_left_draft(self, session: AsyncSession, user: User, company: UUID) -> None:
    # The same gate as the other line commands.
    run, employee, _ = await _draft_with_employee(session, company, user, status="review")
    await _claim(session, company, user, employee)
    result = await add_open_expense_claims_to_payslip(session, company_id=company, salary_run_id=str(run), employee_id=str(employee))
    assert result["ok"] is False and result["code"] == "SALARY_RUN_LINE_NOT_DRAFT"
    assert await count(session, "SELECT count(*) FROM salary_line_items WHERE company_id = :c", c=company) == 0

  async def test_refuses_an_employee_who_is_not_on_the_run(self, session: AsyncSession, user: User, company: UUID) -> None:
    run, _, _ = await _draft_with_employee(session, company, user)
    stranger = await insert_employee(session, company, user.id, personnummer="190101010008")
    result = await add_open_expense_claims_to_payslip(session, company_id=company, salary_run_id=str(run), employee_id=str(stranger))
    assert result["ok"] is False and result["code"] == "SALARY_RUN_EMPLOYEE_NOT_FOUND"

  async def test_answers_salary_run_no_open_expense_claims_when_nothing_is_left_to_add(self, session: AsyncSession, user: User, company: UUID) -> None:
    run, employee, _ = await _draft_with_employee(session, company, user)
    result = await add_open_expense_claims_to_payslip(session, company_id=company, salary_run_id=str(run), employee_id=str(employee))
    assert result["ok"] is False and result["code"] == "SALARY_RUN_NO_OPEN_EXPENSE_CLAIMS"

  async def test_inserts_one_tax_free_expense_reimbursement_line_per_claim_linked_with_the_claim_account_and_amount(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run, employee, sre = await _draft_with_employee(session, company, user)
    a = await _claim(session, company, user, employee, amount_sek=Decimal("250.50"))
    b = await _claim(session, company, user, employee, description="Tåg", expense_date="2026-06-03", amount_sek=1196)

    result = await add_open_expense_claims_to_payslip(session, company_id=company, salary_run_id=str(run), employee_id=str(employee))

    assert result["ok"] is True
    assert result["data"]["claim_count"] == 2
    assert result["data"]["total_sek"] == Decimal("1446.5")
    assert len(result["data"]["lines"]) == 2
    rows = (await session.execute(text("SELECT * FROM salary_line_items WHERE salary_run_employee_id = :s ORDER BY sort_order"), {"s": sre})).mappings().all()
    expected = {
      "salary_run_employee_id": sre,
      "company_id": company,
      "item_type": "expense_reimbursement",
      "is_taxable": False,
      "is_avgift_basis": False,
      "is_vacation_basis": False,
      "is_gross_deduction": False,
      "is_net_deduction": False,
      "account_number": "2820",
    }
    assert {k: rows[0][k] for k in expected} == expected
    assert (rows[0]["description"], rows[0]["amount"], rows[0]["sort_order"], rows[0]["source_expense_claim_id"]) == (
      "Utlägg: Kabel (2026-06-01)",
      Decimal("250.50"),
      500,
      a,
    )
    assert (rows[1]["amount"], rows[1]["sort_order"], rows[1]["source_expense_claim_id"]) == (Decimal("1196.00"), 501, b)

  async def test_maps_the_partial_unique_index_violation_to_expense_claim_already_on_payslip(self, session: AsyncSession, user: User, company: UUID) -> None:
    run, employee, _ = await _draft_with_employee(session, company, user)
    await _claim(session, company, user, employee, amount_sek=100)
    await refuse(session, "salary_line_items", when="BEFORE INSERT", message="duplicate key value violates unique constraint", errcode="23505")
    result = await add_open_expense_claims_to_payslip(session, company_id=company, salary_run_id=str(run), employee_id=str(employee))
    assert result["ok"] is False and result["code"] == "EXPENSE_CLAIM_ALREADY_ON_PAYSLIP"


@pytest.mark.asyncio
class TestFindPayslipLineForClaim:
  async def test_returns_none_when_the_claim_is_on_no_payslip(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    claim = await _claim(session, company, user, employee)
    assert await find_payslip_line_for_claim(session, company, str(claim)) is None

  async def test_flattens_the_line_run_employee_run_embed(self, session: AsyncSession, user: User, company: UUID) -> None:
    run, employee, sre = await _draft_with_employee(session, company, user, status="review")
    claim = await _claim(session, company, user, employee)
    line = await insert_line_item(session, company, sre, item_type="expense_reimbursement", amount=250.5, source_expense_claim_id=claim)
    assert await find_payslip_line_for_claim(session, company, str(claim)) == {
      "line_id": str(line),
      "salary_run_id": str(run),
      "run_status": "review",
      "period_year": 2026,
      "period_month": 6,
    }
    # Scoped to the company.
    assert await find_payslip_line_for_claim(session, uuid4(), str(claim)) is None


def _roster(employee: Any, lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{"employee_id": str(employee), "line_items": lines}]


@pytest.mark.asyncio
class TestAssertLinkedExpenseClaimsOpen:
  async def test_is_a_no_op_without_linked_lines_no_query_at_all(self, session: AsyncSession, user: User, company: UUID) -> None:
    await session.execute(text("ALTER TABLE expense_claims RENAME TO expense_claims_gone"))
    result = await assert_linked_expense_claims_open(session, company, _roster(uuid4(), [{"item_type": "monthly_salary", "amount": 30000}]))
    assert result == {"ok": True, "claim_count": 0}
    assert roster_has_linked_expense_claims(_roster(uuid4(), [{"item_type": "monthly_salary"}])) is False

  async def test_passes_when_every_linked_claim_is_registered_for_the_right_employee_at_the_line_amount(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    employee = await insert_employee(session, company, user.id)
    claim = await _claim(session, company, user, employee, amount_sek=Decimal("250.50"))
    roster = _roster(employee, [{"item_type": "expense_reimbursement", "amount": 250.5, "source_expense_claim_id": str(claim)}])
    assert await assert_linked_expense_claims_open(session, company, roster) == {"ok": True, "claim_count": 1}
    assert roster_has_linked_expense_claims(_roster(employee, [{"source_expense_claim_id": str(claim)}])) is True

  async def test_names_every_problem_paid_missing_wrong_employee_drifted_amount(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    other = await insert_employee(session, company, user.id, personnummer="190101010008")
    paid = await _claim(session, company, user, employee, amount_sek=100)
    # A paid claim carries its payout batch (expense_claims_check1); only the status matters here.
    await session.execute(text("ALTER TABLE expense_claims DROP CONSTRAINT expense_claims_check1"))
    await session.execute(text("UPDATE expense_claims SET status = 'paid' WHERE id = :id"), {"id": paid})
    gone = str(uuid4())
    wrong_employee = await _claim(session, company, user, other, amount_sek=100)
    drift = await _claim(session, company, user, employee, amount_sek=99)

    result = await assert_linked_expense_claims_open(
      session,
      company,
      _roster(
        employee,
        [
          {"amount": 100, "source_expense_claim_id": str(paid)},
          {"amount": 100, "source_expense_claim_id": gone},
          {"amount": 100, "source_expense_claim_id": str(wrong_employee)},
          {"amount": 100, "source_expense_claim_id": str(drift)},
        ],
      ),
    )

    assert result == {
      "ok": False,
      "code": "SALARY_RUN_EXPENSE_CLAIM_NOT_OPEN",
      "details": {
        "claims": [
          {"claim_id": str(paid), "reason": "not_open"},
          {"claim_id": gone, "reason": "missing"},
          {"claim_id": str(wrong_employee), "reason": "employee_mismatch"},
          {"claim_id": str(drift), "reason": "amount_mismatch"},
        ]
      },
    }


@pytest.fixture
def settle_rpc(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  """purchasing's settle_expense_claims_via_salary_run (the TS's mocked supabase.rpc): records each call and answers
  `result` (or raises `error`)."""
  state: dict[str, Any] = {"calls": [], "result": None, "error": None}

  async def fake(session: AsyncSession, company_id: Any, salary_run_id: Any, user_id: Any = None) -> Any:
    state["calls"].append({"p_company_id": company_id, "p_salary_run_id": salary_run_id, "p_user_id": user_id})
    if state["error"] is not None:
      raise state["error"]
    return state["result"]

  monkeypatch.setattr(expenses, "settle_expense_claims_via_salary_run", fake)
  return state


@pytest.mark.asyncio
class TestSettleExpenseClaimsForBookedRun:
  ARGS: dict[str, Any] = {"company_id": "company-1", "user_id": "user-1", "salary_run_id": "run-1"}

  async def test_calls_the_rpc_with_the_run_and_maps_the_batches(self, session: AsyncSession, settle_rpc: dict[str, Any]) -> None:
    settle_rpc["result"] = {
      "ok": True,
      "claim_count": 2,
      "already_settled": 0,
      "total_sek": "1446.50",
      "batches": [{"batch_id": "b-1", "employee_id": "emp-1", "total_sek": "1446.50", "claim_count": 2}],
    }
    result = await settle_expense_claims_for_booked_run(session, **self.ARGS)
    assert result == {
      "ok": True,
      "data": {
        "claim_count": 2,
        "already_settled": 0,
        "total_sek": Decimal("1446.5"),
        "batches": [{"batch_id": "b-1", "employee_id": "emp-1", "total_sek": Decimal("1446.5"), "claim_count": 2}],
      },
    }
    assert settle_rpc["calls"] == [{"p_company_id": "company-1", "p_salary_run_id": "run-1", "p_user_id": "user-1"}]

  async def test_echoes_an_rpc_refusal_code_with_its_details(self, session: AsyncSession, settle_rpc: dict[str, Any]) -> None:
    settle_rpc["result"] = {"ok": False, "code": "CLAIM_NOT_OPEN", "details": {"claim_id": "c-a"}}
    assert await settle_expense_claims_for_booked_run(session, **self.ARGS) == {"ok": False, "code": "CLAIM_NOT_OPEN", "detail": '{"claim_id":"c-a"}'}

  async def test_reports_a_database_error_as_settle_failed_with_the_message(self, session: AsyncSession, settle_rpc: dict[str, Any]) -> None:
    try:
      async with session.begin_nested():
        await session.execute(text("SELECT pg_temp_nonexistent_fn()"))
    except DBAPIError as err:
      settle_rpc["error"] = err
    result = await settle_expense_claims_for_booked_run(session, **self.ARGS)
    assert result["ok"] is False and result["code"] == "SETTLE_FAILED"
    assert "pg_temp_nonexistent_fn" in result["detail"]
