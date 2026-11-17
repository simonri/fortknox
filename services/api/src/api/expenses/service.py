"""Expense claim (utlägg) services. Stubs for the parts other modules need before purchasing is ported (PLAN 4.10)."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def settle_expense_claims_via_salary_run(session: AsyncSession, company_id: UUID, salary_run_id: UUID, user_id: UUID | None = None) -> dict[str, Any]:
  """The `settle_expense_claims_via_salary_run(p_company_id, p_salary_run_id, p_user_id)` RPC (db_objects: purchasing,
  python_service; called by src/lib/salary/book-run.ts after the salary verifikat is posted): mark the registered
  expense claims behind a booked run's expense_reimbursement lines paid, with one expense_payout_batches row per
  (employee, liability account) pointing at the salary verifikat (payout_date = the run's payment_date, cash_account
  '1930', notes 'Utbetalt via lön YYYY-MM'). It posts no verifikat of its own.

  The actor is the session user, or `user_id` on the trusted server path; no actor, or one that is not an
  owner/admin/member of the company, gets {ok: false, code: 'FORBIDDEN'}. The run is locked FOR UPDATE and refused
  with SALARY_RUN_NOT_FOUND, SALARY_RUN_NOT_BOOKED (details.status) or SALARY_ENTRY_NOT_POSTED (salary_entry_id must
  be a posted salary_payment entry of this run). Every claim is locked and validated before any write: one already
  paid by a batch on this salary entry counts as already_settled (idempotent retry); one paid otherwise is
  CLAIM_NOT_OPEN, an employee mismatch CLAIM_EMPLOYEE_MISMATCH, and round(line amount, 2) <> amount_sek
  CLAIM_AMOUNT_MISMATCH (details claim_id, line_amount, claim_amount). Success returns {ok, salary_run_id,
  journal_entry_id, batches: [{batch_id, employee_id, total_sek, claim_count}], claim_count, already_settled,
  total_sek}."""
  raise PortStub("function:settle_expense_claims_via_salary_run")


async def match_expense_payout(ctx: Any, input_: dict[str, Any], *, dry_run: bool = False) -> Any:
  """src/lib/expenses/expense-claim-actions.ts matchExpensePayout: book an outgoing SEK bank row as the repayment of
  one person's registered utlägg (`input_` {transaction_id, claim_ids}), linked to the voucher inside the payout RPC;
  an OperationOutcome whose data is {batch_id, journal_entry_id, voucher_number, total_sek, claim_count,
  transaction_id}. Refusals: TX_CATEGORIZE_TX_NOT_FOUND, EXPENSE_PAYOUT_MATCH_NOT_EXPENSE / _CURRENCY /
  _TX_ALREADY_LINKED / _AMOUNT and the payout codes. Stub (PLAN 4.10) for banking.api.02's
  POST /transactions/{id}/match-expense-payout."""
  raise PortStub("src/lib/expenses/expense-claim-actions.ts:matchExpensePayout")
