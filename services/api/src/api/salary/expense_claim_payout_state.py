"""Whether an expense claim (utlägg) still waits for a payout of its own (src/lib/salary/expense-claim-payout-state.ts).

A registered claim is repaid by a transfer or with a salary: a claim on a payslip line stays 'registered' until the run
is booked, so the status alone does not say that somebody is owed a transfer (crm#1942).

Behaving PortStub (PLAN 4.10), needed by purchasing.delta.08: the TS bodies of readPayslipLinesForClaims and
withExpenseClaimPayoutState, whose readers list claims today. salary.api.11 owns the file and ports
listExpenseClaimsAwaitingPayout and its suite.
"""

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.salary.rows import attempt, db_message, json_rows


async def read_payslip_lines_for_claims(session: AsyncSession, company_id: Any, claim_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
  """The payslip lines the given claims are on, by claim id: {line_id, salary_run}. A claim on no payslip has no entry;
  lines of every run status count. `salary_run` is None only when the run row could not be read."""
  ids = list(dict.fromkeys(claim_ids))
  if not ids:
    return {}
  read = await attempt(
    session,
    "SELECT li.id AS line_id, li.source_expense_claim_id, r.id AS salary_run_id, r.status, r.period_year, r.period_month, r.payment_date "
    + "FROM salary_line_items li LEFT JOIN salary_run_employees sre ON sre.id = li.salary_run_employee_id "
    + "LEFT JOIN salary_runs r ON r.id = sre.salary_run_id "
    + "WHERE li.company_id = :c AND li.source_expense_claim_id = ANY(CAST(CAST(:ids AS text[]) AS uuid[]))",
    {"c": company_id, "ids": ids},
  )
  if read.error is not None:
    raise RuntimeError(f"Failed to read the claims' payslip lines: {db_message(read.error)}")
  run_keys = ("salary_run_id", "status", "period_year", "period_month", "payment_date")
  return {
    row["source_expense_claim_id"]: {
      "line_id": row["line_id"],
      "salary_run": {key: row[key] for key in run_keys} if row["salary_run_id"] is not None else None,
    }
    for row in json_rows(read)
  }


async def with_expense_claim_payout_state(session: AsyncSession, company_id: Any, claims: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """The claims with `awaits_payout` (registered and on no payslip line) and `salary_run` (the run that repays a
  registered claim on a payslip). Only registered claims are looked up."""
  lines = await read_payslip_lines_for_claims(session, company_id, [str(c["id"]) for c in claims if c["status"] == "registered"])
  out = []
  for claim in claims:
    line = lines.get(str(claim["id"])) if claim["status"] == "registered" else None
    out.append({**claim, "awaits_payout": claim["status"] == "registered" and line is None, "salary_run": line["salary_run"] if line else None})
  return out
