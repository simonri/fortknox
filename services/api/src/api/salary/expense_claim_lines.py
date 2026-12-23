"""Employee expense claims (utlägg) paid through a salary run (port of src/lib/salary/expense-claim-lines.ts, ported
early by salary.api.01; settleExpenseClaimsForBookedRun calls purchasing's settle_expense_claims_via_salary_run).

"Lägg till öppna utlägg" puts every registered, unscheduled claim of an employee on a draft run's payslip as tax-free
expense_reimbursement lines linked by source_expense_claim_id (#2331). The server resolves the claims; a client never
sends amounts. Amounts are roundOre'd on the doubles PostgREST handed the TS.
"""

from typing import Any

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_stringify
from api.common.port_stub import PortStub
from api.expenses import service as expenses
from api.invoices.service import OperationOutcome
from api.money import from_double, round_ore_double, sum_ore, to_double
from api.salary.invalidate_calculation import invalidate_run_calculation
from api.salary.line_item_roles import payslip_line_flags
from api.salary.payslip_lines import assert_run_draft, resolve_run_employee
from api.salary.rows import attempt, db_message, insert_many_returning, json_rows, sqlstate

EXPENSE_REIMBURSEMENT_SORT_ORDER = 500

LINE_COLUMNS = (
  "id, salary_run_employee_id, company_id, item_type, description, quantity, unit_price, amount, "
  + "is_taxable, is_avgift_basis, is_vacation_basis, is_gross_deduction, is_net_deduction, "
  + "account_number, sort_order, source_expense_claim_id, created_at, updated_at"
)


class ExpenseClaimReadError(Exception):
  pass


async def list_open_expense_claims_for_employee(session: AsyncSession, company_id: Any, employee_id: str) -> list[dict[str, Any]]:
  """The employee's registered claims not yet on any payslip, oldest first; amount_sek roundOre'd."""
  claims = await attempt(
    session,
    "SELECT id, description, expense_date, amount_sek, liability_account FROM expense_claims WHERE company_id = :c "
    + "AND employee_id = CAST(CAST(:e AS text) AS uuid) AND status = 'registered' ORDER BY expense_date ASC, id ASC",
    {"c": company_id, "e": employee_id},
  )
  if claims.error is not None:
    raise ExpenseClaimReadError(f"Failed to list open expense claims: {db_message(claims.error)}")
  rows = json_rows(claims)
  if not rows:
    return []
  linked = await attempt(
    session,
    "SELECT source_expense_claim_id FROM salary_line_items WHERE company_id = :c AND source_expense_claim_id::text = ANY(CAST(:ids AS text[]))",
    {"c": company_id, "ids": [r["id"] for r in rows]},
  )
  if linked.error is not None:
    raise ExpenseClaimReadError(f"Failed to read scheduled expense claims: {db_message(linked.error)}")
  scheduled = {str(r["source_expense_claim_id"]) for r in linked.rows if r["source_expense_claim_id"]}
  return [{**r, "amount_sek": round_ore_double(to_double(r["amount_sek"]))} for r in rows if r["id"] not in scheduled]


def _total(claims: list[dict[str, Any]]) -> Any:
  return sum_ore([from_double(c["amount_sek"]) for c in claims])


async def add_open_expense_claims_to_payslip(session: AsyncSession, *, company_id: Any, salary_run_id: str, employee_id: str) -> dict[str, Any]:
  gate = await assert_run_draft(session, company_id, salary_run_id)
  if not gate["ok"]:
    return gate
  sre = await resolve_run_employee(session, company_id, salary_run_id, {"employeeId": employee_id})
  if not sre["ok"]:
    return sre
  claims = await list_open_expense_claims_for_employee(session, company_id, employee_id)
  if not claims:
    return {"ok": False, "code": "SALARY_RUN_NO_OPEN_EXPENSE_CLAIMS"}

  rows = [
    {
      "salary_run_employee_id": sre["data"]["id"],
      "company_id": str(company_id),
      "item_type": "expense_reimbursement",
      "description": f"Utlägg: {claim['description']} ({claim['expense_date']})",
      "quantity": None,
      "unit_price": None,
      "amount": from_double(claim["amount_sek"]),
      **payslip_line_flags("expense_reimbursement"),
      "account_number": claim["liability_account"],
      "sort_order": EXPENSE_REIMBURSEMENT_SORT_ORDER + index,
      "source_expense_claim_id": claim["id"],
    }
    for index, claim in enumerate(claims)
  ]
  invalidated = await invalidate_run_calculation(session, company_id, salary_run_employee_id=sre["data"]["id"])
  if invalidated:
    return invalidated
  created = await insert_many_returning(session, "salary_line_items", rows, returning=LINE_COLUMNS)
  if created.error is not None:
    if sqlstate(created.error) == "23505":
      return {"ok": False, "code": "EXPENSE_CLAIM_ALREADY_ON_PAYSLIP"}
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(created.error)}}
  return {"ok": True, "data": {"lines": json_rows(created), "claim_count": len(claims), "total_sek": _total(claims)}}


async def attach_open_expense_claims(
  session: AsyncSession, log: Any, *, company_id: Any, salary_run_id: str, employee_id: str, dry_run: bool = False
) -> OperationOutcome:
  """The operation behind the dashboard route, v1 salary-runs.attach-expense-claims and the MCP tool."""
  try:
    if not dry_run:
      result = await add_open_expense_claims_to_payslip(session, company_id=company_id, salary_run_id=salary_run_id, employee_id=employee_id)
      if not result["ok"]:
        return OperationOutcome(ok=False, code=result["code"], details=result.get("details"))
      return OperationOutcome(ok=True, data=result["data"], created=True)

    gate = await assert_run_draft(session, company_id, salary_run_id)
    if not gate["ok"]:
      return OperationOutcome(ok=False, code=gate["code"], details=gate.get("details"))
    sre = await resolve_run_employee(session, company_id, salary_run_id, {"employeeId": employee_id})
    if not sre["ok"]:
      return OperationOutcome(ok=False, code=sre["code"], details=sre.get("details"))
    claims = await list_open_expense_claims_for_employee(session, company_id, employee_id)
    if not claims:
      return OperationOutcome(ok=False, code="SALARY_RUN_NO_OPEN_EXPENSE_CLAIMS")
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "salary_run_id": salary_run_id,
        "employee_id": employee_id,
        "claim_count": len(claims),
        "total_sek": _total(claims),
        "claims": [
          {
            "expense_claim_id": c["id"],
            "description": c["description"],
            "expense_date": c["expense_date"],
            "amount_sek": from_double(c["amount_sek"]),
            "liability_account": c["liability_account"],
          }
          for c in claims
        ],
        "note": "Tax-free expense_reimbursement lines; recalculate the run afterwards. Booking the run marks these claims paid.",
      },
    )
  except Exception as err:
    log.exception("attach expense claims to payslip failed")
    return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=err)


async def find_payslip_line_for_claim(session: AsyncSession, company_id: Any, claim_id: str) -> dict[str, Any] | None:
  """The payslip line a claim is on, with its run, or None."""
  found = await attempt(
    session,
    "SELECT li.id, r.id AS run_id, r.status, r.period_year, r.period_month FROM salary_line_items li "
    + "LEFT JOIN salary_run_employees sre ON sre.id = li.salary_run_employee_id LEFT JOIN salary_runs r ON r.id = sre.salary_run_id "
    + "WHERE li.company_id = :c AND li.source_expense_claim_id = CAST(CAST(:id AS text) AS uuid)",
    {"c": company_id, "id": claim_id},
  )
  if found.error is not None:
    raise ExpenseClaimReadError(f"Failed to look up the claim's payslip line: {db_message(found.error)}")
  if len(found.rows) > 1:
    raise ExpenseClaimReadError("Failed to look up the claim's payslip line: JSON object requested, multiple (or no) rows returned")
  if not found.rows or found.rows[0]["run_id"] is None:
    return None
  row = found.rows[0]
  return {
    "line_id": str(row["id"]),
    "salary_run_id": str(row["run_id"]),
    "run_status": row["status"],
    "period_year": row["period_year"],
    "period_month": row["period_month"],
  }


def _linked_claim_lines(roster: list[dict[str, Any]]) -> list[dict[str, Any]]:
  linked: list[dict[str, Any]] = []
  for sre in roster:
    for li in sre.get("line_items") or []:
      claim_id = li.get("source_expense_claim_id")
      if not isinstance(claim_id, str) or not claim_id:
        continue
      try:
        amount = to_double(li.get("amount")) if li.get("amount") is not None else 0.0
      except (TypeError, ValueError, ArithmeticError):
        amount = 0.0
      linked.append({"claim_id": claim_id, "employee_id": sre["employee_id"], "amount": amount if amount == amount else 0.0})
  return linked


def roster_has_linked_expense_claims(roster: list[dict[str, Any]]) -> bool:
  return bool(_linked_claim_lines(roster))


async def assert_linked_expense_claims_open(session: AsyncSession, company_id: Any, roster: list[dict[str, Any]]) -> dict[str, Any]:
  """Every claim a payslip line carries is still registered, the same person's and the same amount (to the öre)."""
  linked = _linked_claim_lines(roster)
  if not linked:
    return {"ok": True, "claim_count": 0}
  found = await attempt(
    session,
    "SELECT id, status, employee_id, amount_sek FROM expense_claims WHERE company_id = :c AND id::text = ANY(CAST(:ids AS text[]))",
    {"c": company_id, "ids": list(dict.fromkeys(line["claim_id"] for line in linked))},
  )
  if found.error is not None:
    raise ExpenseClaimReadError(f"Failed to verify the payslip's expense claims: {db_message(found.error)}")
  by_id = {c["id"]: c for c in json_rows(found)}
  problems: list[dict[str, str]] = []
  for line in linked:
    claim = by_id.get(line["claim_id"])
    if claim is None:
      problems.append({"claim_id": line["claim_id"], "reason": "missing"})
    elif claim["status"] != "registered":
      problems.append({"claim_id": line["claim_id"], "reason": "not_open"})
    elif claim["employee_id"] != line["employee_id"]:
      problems.append({"claim_id": line["claim_id"], "reason": "employee_mismatch"})
    elif round_ore_double(line["amount"]) != round_ore_double(to_double(claim["amount_sek"])):
      problems.append({"claim_id": line["claim_id"], "reason": "amount_mismatch"})
  if problems:
    return {"ok": False, "code": "SALARY_RUN_EXPENSE_CLAIM_NOT_OPEN", "details": {"claims": problems}}
  return {"ok": True, "claim_count": len(linked)}


async def settle_expense_claims_for_booked_run(session: AsyncSession, *, company_id: Any, user_id: Any, salary_run_id: str) -> dict[str, Any]:
  """Mark the claims a booked run repays paid (purchasing's settle_expense_claims_via_salary_run): one payout batch
  per employee and liability account pointing at the salary verifikat, no verifikat of its own. Idempotent."""
  try:
    row = await expenses.settle_expense_claims_via_salary_run(session, company_id, salary_run_id, user_id)
  except DBAPIError as err:
    return {"ok": False, "code": "SETTLE_FAILED", "detail": db_message(err)}
  except PortStub as err:
    # The RPC not existing yet is the TS's failed rpc call: logged by the caller, the booking stands.
    return {"ok": False, "code": "SETTLE_FAILED", "detail": str(err)}
  if not row:
    return {"ok": False, "code": "SETTLE_FAILED", "detail": "empty RPC response"}
  if not row.get("ok"):
    return {"ok": False, "code": row.get("code") or "SETTLE_FAILED", "detail": js_stringify(row["details"]) if row.get("details") else None}
  return {
    "ok": True,
    "data": {
      "claim_count": row.get("claim_count") or 0,
      "already_settled": row.get("already_settled") or 0,
      "total_sek": from_double(round_ore_double(to_double(row.get("total_sek") or 0))),
      "batches": [
        {
          "batch_id": b["batch_id"],
          "employee_id": b["employee_id"],
          "total_sek": from_double(round_ore_double(to_double(b["total_sek"]))),
          "claim_count": b["claim_count"],
        }
        for b in row.get("batches") or []
      ],
    },
  }
