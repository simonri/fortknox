"""The record of a kollektivavtal confirmation that keeps sammalöneregeln after a changed employment degree (port of
src/lib/salary/sammaloneregeln-kollektivavtal-record.ts, ported early by salary.delta.01).

Semesterlagen 16 § andra stycket 3-4 moves such an employee to procentregeln; a central kollektivavtal may deviate (2 a §
andra stycket). Who gave that word, when, and for which change is kept in audit_log as a GUARD_BYPASSED row. Ids and the
two degrees only: never the personnummer, the name or the salary. The employee is already saved when this runs, so every
failure is logged at error level and swallowed.

The second confirmation recorded here: a payslip row that pays semesterlön for rörliga lönedelar with the salary
(salary_line_items.settles_variable_vacation_pay; semesterlagen 16 a § tredje stycket, 26 § andra stycket). The mark
rests on that record, so this one reports whether it was written: the caller records it before the row is inserted, under
the row's id, and writes no row when it was not.
"""

from typing import Any, Final

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.actor_context import get_actor
from api.common.logger import create_logger

log = create_logger("salary/sammaloneregeln-kollektivavtal-record")

# `new_state.guard` discriminators: stable contracts, not messages.
SAMMALONEREGELN_DEGREE_CHANGE_GUARD: Final = "employee_sammaloneregeln_degree_change"
VARIABLE_VACATION_PAY_WITH_SALARY_GUARD: Final = "salary_line_variable_vacation_pay_with_salary"

_INSERT = text("""
  INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_type, actor_label, old_state, new_state, description)
  VALUES (CAST(:user_id AS uuid), CAST(:company_id AS uuid), 'GUARD_BYPASSED', :table_name, CAST(:record_id AS uuid), :actor_type, :actor_label,
          :old_state, :new_state, :description)
""").bindparams(bindparam("old_state", type_=JSONB(none_as_null=True)), bindparam("new_state", type_=JSONB))


async def _insert(
  session: AsyncSession,
  *,
  user_id: Any,
  company_id: Any,
  table_name: str,
  record_id: str,
  old_state: dict[str, Any] | None,
  new_state: dict[str, Any],
  description: str,
) -> None:
  # Every door runs inside a commit-actor scope, so the credential is known here.
  actor = get_actor()
  async with session.begin_nested():
    await session.execute(
      _INSERT,
      {
        "user_id": str(user_id) if user_id is not None else None,
        "company_id": str(company_id),
        "table_name": table_name,
        "record_id": str(record_id),
        "actor_type": actor.type if actor is not None else "user",
        "actor_label": actor.label if actor is not None else None,
        "old_state": old_state,
        "new_state": new_state,
        "description": description,
      },
    )


def _number(value: float) -> int | float:
  """A degree as the TS's JSON and template literals print it (80, not 80.0)."""
  return int(value) if value == int(value) else value


async def record_sammaloneregeln_kollektivavtal(
  session: AsyncSession, *, company_id: Any, employee_id: str, user_id: Any, employment_degree_from: float, employment_degree_to: float
) -> None:
  """`user_id`: the person the change is attributed to (for a key, its owner or sponsor)."""
  from_, to = _number(employment_degree_from), _number(employment_degree_to)
  try:
    await _insert(
      session,
      user_id=user_id,
      company_id=company_id,
      table_name="employees",
      record_id=employee_id,
      old_state={"employment_degree": from_, "vacation_rule": "sammaloneregeln"},
      new_state={
        "guard": SAMMALONEREGELN_DEGREE_CHANGE_GUARD,
        "reason": "kollektivavtal",
        "employee_id": str(employee_id),
        "employment_degree_from": from_,
        "employment_degree_to": to,
        "vacation_rule": "sammaloneregeln",
      },
      description=(
        f"Sammalöneregeln kept after the employment degree changed from {from_} % to {to} %: "
        + "a central kollektivavtal was confirmed (semesterlagen 2 a §, 16 § andra stycket 3-4)"
      ),
    )
  except Exception as err:
    # error, not warn: a dropped row leaves the confirmation without a trace.
    log.error(  # noqa: TRY400 - Logger has no exception(); the error is an argument
      "audit_log insert failed for the sammalöneregeln kollektivavtal confirmation",
      err,
      {"companyId": str(company_id), "employeeId": str(employee_id)},
    )


async def record_variable_vacation_pay_kollektivavtal(
  session: AsyncSession, *, company_id: Any, employee_id: str, salary_run_id: str, salary_line_item_id: str
) -> bool:
  """Records the confirmation behind a row marked settles_variable_vacation_pay. True when the audit row was written; a
  failure is logged and answered False, never raised."""
  actor = get_actor()
  try:
    await _insert(
      session,
      user_id=actor.user_id if actor is not None else None,
      company_id=company_id,
      table_name="salary_line_items",
      record_id=salary_line_item_id,
      old_state=None,
      new_state={
        "guard": VARIABLE_VACATION_PAY_WITH_SALARY_GUARD,
        "reason": "kollektivavtal",
        "employee_id": str(employee_id),
        "salary_run_id": str(salary_run_id),
        "salary_line_item_id": str(salary_line_item_id),
        "vacation_rule": "sammaloneregeln",
      },
      description=(
        "Semesterlön för rörliga lönedelar paid with the salary: a central kollektivavtal was confirmed "
        + "(semesterlagen 2 a § andra stycket, 16 a § tredje stycket, 26 § andra stycket)"
      ),
    )
  except Exception as err:
    log.error(  # noqa: TRY400 - Logger has no exception(); the error is an argument
      "audit_log insert failed for the variable vacation pay kollektivavtal confirmation",
      err,
      {"companyId": str(company_id), "salaryLineItemId": str(salary_line_item_id)},
    )
    return False
  return True
