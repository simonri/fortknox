"""Salary-run approval: the one rule set every door applies before a run is authorized for payment, and the review ->
approved step itself (port of src/lib/salary/approve-run.ts, ported early by salary.delta.02).

  - blocking: a roster row without a calculation and, for a run still in draft (the MCP walk skips the review step), a
    run never calculated. Never overridable.
  - bank details: an employee with a payout whose clearing and account number name no payable account. A zero payout
    needs no destination. Overridable where the door offers it: the payment-file step refuses them anyway.
  - warnings: F-skatt not verified, and no email (the lönebesked cannot be sent).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.observability.redact import iso_string
from api.events.bus import event_bus
from api.events.types import SalaryRunApproved, event
from api.salary.calculation_state import run_calculation_state
from api.salary.payment.bank_account import employee_bank_details_remark
from api.salary.payment.effective_net import effective_net_payout_double
from api.salary.rows import attempt, json_row, json_rows, update_returning
from api.salary.ytd import refresh_run_ytd

NOT_CALCULATED_SV = "Lönekörningen är inte beräknad: beräkna den först."

# The roster columns validate_run_for_approval reads.
APPROVAL_ROSTER_SQL = (
  "SELECT sre.employee_id, sre.calculation_breakdown, sre.net_salary, sre.tax_withheld, sre.tax_withheld_override, "
  + "(SELECT jsonb_build_object('first_name', e.first_name, 'last_name', e.last_name, 'clearing_number', e.clearing_number, "
  + "'bank_account_number', e.bank_account_number, 'email', e.email, 'f_skatt_status', e.f_skatt_status) "
  + "FROM employees e WHERE e.id = sre.employee_id) AS employee FROM salary_run_employees sre "
  + "WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c ORDER BY sre.created_at, sre.ctid"
)


@dataclass(slots=True)
class RunApprovalVerdict:
  uncalculated: list[str] = field(default_factory=list)
  """Employees without a calculation, by name (employee id when nameless)."""
  blocking: list[str] = field(default_factory=list)
  """Never overridable: one sentence per problem."""
  bank_details: list[str] = field(default_factory=list)
  """Overridable where the door allows it: one sentence per employee."""
  warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ApproveRunResult:
  ok: bool
  run: dict[str, Any] | None = None
  warnings: list[str] = field(default_factory=list)
  verdict: RunApprovalVerdict | None = None
  code: str = ""
  details: dict[str, Any] | None = None
  db_error: Any = None


def _employee_name(row: Mapping[str, Any]) -> str:
  emp = row.get("employee")
  name = f"{emp.get('first_name') or ''} {emp.get('last_name') or ''}".strip() if emp else ""
  return name or str(row["employee_id"])


def validate_run_for_approval(roster: Sequence[Mapping[str, Any]], run: Mapping[str, Any] | None = None) -> RunApprovalVerdict:
  """Every problem with approving this roster, across all employees so the caller fixes them in one pass. `run`, when
  given and still a draft, adds the review step's rule: a run never calculated is refused even with an empty roster."""
  verdict = RunApprovalVerdict()
  if run is not None and run["status"] == "draft" and run_calculation_state(run, roster) == "not_calculated":
    verdict.blocking.append(NOT_CALCULATED_SV)
  for row in roster:
    name = _employee_name(row)
    if row.get("calculation_breakdown") is None:
      verdict.uncalculated.append(name)
      verdict.blocking.append(f"{name}: Beräkning saknas, kör beräkning först")
    emp = row.get("employee")
    if not emp:
      continue
    if emp.get("f_skatt_status") == "not_verified":
      verdict.warnings.append(f"{name}: F-skatt ej verifierad: 30% skatteavdrag och fulla avgifter tillämpas (f-skatt.md)")
    remark = employee_bank_details_remark(name, emp.get("clearing_number"), emp.get("bank_account_number")) if effective_net_payout_double(row) > 0 else None
    if remark:
      verdict.bank_details.append(remark)
    if not emp.get("email"):
      verdict.warnings.append(f"{name}: E-post saknas, lönebesked kan inte skickas")
  return verdict


async def emit_run_approved(session: AsyncSession, *, company_id: Any, user_id: Any, salary_run_id: str, log: Any) -> None:
  """salary_run.approved, never raising: the approval stands whatever a subscriber does."""
  try:
    await event_bus.emit(
      event(SalaryRunApproved(salary_run_id=salary_run_id, approved_by=str(user_id), user_id=str(user_id), company_id=str(company_id))), session=session
    )
  except Exception as err:
    log.warning("salary_run.approved emit failed", salaryRunId=salary_run_id, message=str(err))


async def approve_reviewed_salary_run(
  session: AsyncSession, *, company_id: Any, user_id: Any, salary_run_id: str, log: Any, force: bool = False, dry_run: bool = False, columns: str = "*"
) -> ApproveRunResult:
  """review -> approved, for the dashboard route and the v1 verb. Refusal codes: SALARY_RUN_NOT_FOUND,
  SALARY_RUN_APPROVE_NOT_REVIEW, SALARY_APPROVE_BLOCKED and SALARY_APPROVE_BANK_DETAILS_MISSING (unless `force`); the
  last two carry the verdict so the door can phrase it. `dry_run` validates without writing (run None). The update is
  locked on status='review': a concurrent approval answers NOT_REVIEW instead of approving and emitting twice."""
  found = await attempt(
    session, "SELECT id, status FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": salary_run_id, "c": company_id}
  )
  if found.error is not None:
    return ApproveRunResult(ok=False, code="SALARY_RUN_APPROVE_FAILED", db_error=found.error)
  if not found.rows:
    return ApproveRunResult(ok=False, code="SALARY_RUN_NOT_FOUND")
  status = found.rows[0]["status"]
  if status != "review":
    return ApproveRunResult(ok=False, code="SALARY_RUN_APPROVE_NOT_REVIEW", details={"current_status": status})

  roster = await attempt(session, APPROVAL_ROSTER_SQL, {"id": salary_run_id, "c": company_id})
  if roster.error is not None:
    return ApproveRunResult(ok=False, code="SALARY_RUN_APPROVE_FAILED", db_error=roster.error)

  verdict = validate_run_for_approval(json_rows(roster))
  if verdict.blocking:
    return ApproveRunResult(ok=False, code="SALARY_APPROVE_BLOCKED", verdict=verdict)
  if verdict.bank_details and not force:
    return ApproveRunResult(ok=False, code="SALARY_APPROVE_BANK_DETAILS_MISSING", verdict=verdict)
  # Forced past missing bank details: the answer keeps the reminder to complete them before the payment file.
  warnings = [*verdict.bank_details, *verdict.warnings] if force else verdict.warnings
  if dry_run:
    return ApproveRunResult(ok=True, warnings=warnings, verdict=verdict)

  approved = await update_returning(
    session,
    "salary_runs",
    {"status": "approved", "approved_by": str(user_id), "approved_at": iso_string(datetime.now(UTC))},
    {"id": salary_run_id, "company_id": company_id, "status": "review"},
    returning=columns,
  )
  if approved.error is not None:
    return ApproveRunResult(ok=False, code="SALARY_RUN_APPROVE_FAILED", db_error=approved.error)
  if not approved.rows:
    return ApproveRunResult(ok=False, code="SALARY_RUN_APPROVE_NOT_REVIEW", details={"reason": "race"})

  # Approval is the first status lönebesked can be sent from: bring the payslip's Ackumulerat up to date. Non-fatal.
  ytd = await refresh_run_ytd(session, company_id=company_id, salary_run_id=salary_run_id)
  if not ytd["ok"]:
    log.warning("YTD refresh failed after approval", salaryRunId=salary_run_id, message=ytd["message"])

  await emit_run_approved(session, company_id=company_id, user_id=user_id, salary_run_id=salary_run_id, log=log)
  return ApproveRunResult(ok=True, run=json_row(approved.rows[0]), warnings=warnings, verdict=verdict)
