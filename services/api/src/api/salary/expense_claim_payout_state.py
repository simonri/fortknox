"""Whether an expense claim (utlägg) still waits for a payout of its own (port of
src/lib/salary/expense-claim-payout-state.ts, ported early by salary.delta.13).

A registered claim is repaid by a transfer (a payout batch) or with a salary (a payslip line pointing at it through
salary_line_items.source_expense_claim_id, #2331). Its status stays 'registered' until the salary run is booked, so the
status alone does not say that somebody is owed a transfer. The one definition (crm#1942): a claim waits for a payout
when it is registered and on no payslip line. Every reader that offers a payout asks here.

The TS split the claim ids over reads of 100 because they travelled in a URL; here one statement takes them all.
"""

from collections.abc import Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.salary.rows import attempt, db_message, json_rows


class ExpenseClaimReadError(Exception):
  pass


async def read_payslip_lines_for_claims(session: AsyncSession, company_id: Any, claim_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
  """`{line_id, salary_run}` of each claim on a payslip, by claim id; a claim on none has no entry. Lines of every run
  status count. salary_run is None only when the run row could not be read: the line alone means it is scheduled."""
  if not claim_ids:
    return {}
  found = await attempt(
    session,
    "SELECT li.id, li.source_expense_claim_id, r.id AS run_id, r.status, r.period_year, r.period_month, r.payment_date "
    + "FROM salary_line_items li LEFT JOIN salary_run_employees sre ON sre.id = li.salary_run_employee_id "
    + "LEFT JOIN salary_runs r ON r.id = sre.salary_run_id "
    + "WHERE li.company_id = :c AND li.source_expense_claim_id = ANY(CAST(CAST(:ids AS text[]) AS uuid[]))",
    {"c": company_id, "ids": [str(claim_id) for claim_id in dict.fromkeys(claim_ids)]},
  )
  if found.error is not None:
    raise ExpenseClaimReadError(f"Failed to read the claims' payslip lines: {db_message(found.error)}")
  return {
    row["source_expense_claim_id"]: {
      "line_id": row["id"],
      "salary_run": {
        "salary_run_id": row["run_id"],
        "status": row["status"],
        "period_year": row["period_year"],
        "period_month": row["period_month"],
        "payment_date": row["payment_date"],
      }
      if row["run_id"] is not None
      else None,
    }
    for row in json_rows(found)
  }


async def with_expense_claim_payout_state(session: AsyncSession, company_id: Any, claims: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
  """The claims with awaits_payout and salary_run (the run that repays a registered claim). Only registered claims are
  looked up: a paid claim waits for nothing, and its payout batch names how it was paid."""
  lines = await read_payslip_lines_for_claims(session, company_id, [str(c["id"]) for c in claims if c["status"] == "registered"])
  states: list[dict[str, Any]] = []
  for claim in claims:
    registered = claim["status"] == "registered"
    line = lines.get(str(claim["id"])) if registered else None
    states.append({**claim, "awaits_payout": registered and line is None, "salary_run": line["salary_run"] if line else None})
  return states


async def list_expense_claims_awaiting_payout(session: AsyncSession, company_id: Any, *, employee_id: str | None = None) -> list[dict[str, Any]]:
  """Every claim that waits for a payout, oldest first: the whole company's, or one employee's."""
  params: dict[str, Any] = {"c": company_id}
  if employee_id:
    params["e"] = str(employee_id)
  found = await attempt(
    session,
    "SELECT id, employee_id, claimant_name, description, expense_date, amount_sek, liability_account FROM expense_claims "
    + "WHERE company_id = :c AND status = 'registered' "
    + ("AND employee_id = CAST(CAST(:e AS text) AS uuid) " if employee_id else "")
    + "ORDER BY expense_date ASC, id ASC",
    params,
  )
  if found.error is not None:
    raise ExpenseClaimReadError(db_message(found.error))
  registered = json_rows(found)
  lines = await read_payslip_lines_for_claims(session, company_id, [c["id"] for c in registered])
  return [c for c in registered if c["id"] not in lines]
