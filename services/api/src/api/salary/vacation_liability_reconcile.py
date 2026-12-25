""" "Stäm av semesterlöneskuld per datum" and the switch of booking method (port of
src/lib/salary/vacation-liability-reconcile.ts, ported early by salary.api.11): the remeasurement
(vacation_liability_remeasure) on a date without a salary run. The operation salary.vacation-liability.reconcile (v1), the
dashboard route and the method switch all call reconcile_vacation_liability, so they refuse and book alike.

Refusals before anything is written: a date still ahead (the runs that would move the liability by then are not booked
yet), no fiscal year covering the date, and a closed or locked period or a date on or before the company lock date
(PERIOD_LOCKED; the database triggers stay the backstop). Nothing to book (every difference within 1 krona) is no refusal:
the answer says nothing was adjusted, so a repeat is harmless.
"""

from collections.abc import Mapping
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import failure
from api.bookkeeping import engine, posting_port
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.dates import today_iso_stockholm
from api.common.db_error import db_error
from api.companies.settings_writer import write_company_settings
from api.public_v1 import service as public_v1
from api.salary import vacation_liability_remeasure
from api.salary.rows import db_message, insert_returning, json_rows, select_rows
from api.salary.vacation_liability_method import VacationLiabilityMethod, vacation_liability_method_from

_PLAN_FIGURES = ("booked_2920", "booked_2940", "computed_liability", "computed_avgifter", "difference_2920", "difference_2940")


def remeasure_description(as_of: str) -> str:
  """The verifikat text of a remeasurement on a date."""
  return f"Semesterlöneskuld per {as_of}"


def reconcile_preview(plan: Mapping[str, Any]) -> dict[str, Any]:
  """The dry run's preview: what would be booked, deterministic for unchanged books."""
  return {
    "as_of": plan["as_of_date"],
    "entry_date": plan["as_of_date"],
    "description": remeasure_description(plan["as_of_date"]),
    "would_post": len(plan["lines"]) > 0,
    **{key: plan[key] for key in _PLAN_FIGURES},
    "lines": [
      {
        "account_number": line["account_number"],
        "debit_amount": line["debit_amount"],
        "credit_amount": line["credit_amount"],
        "line_description": line.get("line_description"),
        **({"dimensions": line["dimensions"]} if line.get("dimensions") else {}),
      }
      for line in plan["lines"]
    ],
    "employees": [
      {
        "employee_id": row["employee_id"],
        "employee_name": row["employee_name"],
        "liability_days": row["days"]["total_days"] if row["days"] else 0,
        **{
          key: row[key]
          for key in (
            "day_value_sek",
            "computed_liability_sek",
            "computed_avgifter_sek",
            "booked_liability_sek",
            "booked_avgifter_sek",
            "adjustment_2920",
            "adjustment_2940",
          )
        },
      }
      for row in plan["rows"]
    ],
  }


async def reconcile_vacation_liability(
  ctx: OperationContext, as_of: str, *, dry_run: bool, kind: Literal["standalone", "method_switch"] = "standalone"
) -> OperationOutcome:
  """`data`: as_of, adjusted (False when every difference stayed within 1 krona: nothing was booked), journal_entry_id,
  voucher_series, voucher_number and the plan's booked, computed and difference figures."""
  session, company_id = ctx.session, ctx.company_id
  today = today_iso_stockholm()
  if as_of > today:
    return failure("VACATION_LIABILITY_DATE_AHEAD", details={"as_of": as_of, "today": today})

  try:
    # A savepoint, so a failed read leaves the request's transaction usable.
    async with session.begin_nested():
      planned = await vacation_liability_remeasure.plan_vacation_liability_remeasure(session, company_id, as_of)
  except Exception:
    ctx.log.exception("vacation liability remeasurement failed", asOf=as_of)
    return failure("VACATION_LIABILITY_RECONCILE_FAILED")
  if not planned["ok"]:
    if planned["code"] == "VALIDATION_ERROR":
      return failure("VACATION_LIABILITY_NO_FISCAL_PERIOD", details={"as_of": as_of})
    ctx.log.error("vacation liability remeasurement failed", code=planned["code"], asOf=as_of, details=planned.get("details"))
    return failure("VACATION_LIABILITY_RECONCILE_FAILED")
  plan = planned["data"]

  if plan["lines"]:
    lock = await public_v1.check_period_lock(session, company_id, as_of)
    if lock.get("locked"):
      details = {key: lock[key] for key in ("reason", "fiscal_period_id") if lock.get(key) is not None}
      return failure("PERIOD_LOCKED", details={**details, "entry_date": as_of})

  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview=reconcile_preview(plan))

  result: dict[str, Any] = {
    "as_of": as_of,
    "adjusted": False,
    "journal_entry_id": None,
    "voucher_series": None,
    "voucher_number": None,
    **{key: plan[key] for key in _PLAN_FIGURES},
  }
  if not plan["lines"]:
    return OperationOutcome(ok=True, data=result)

  fiscal_period_id = await engine.find_fiscal_period(session, company_id, as_of)
  if fiscal_period_id is None:
    return failure("VACATION_LIABILITY_NO_FISCAL_PERIOD", details={"as_of": as_of})

  # The remeasurement's id is the verifikat's source_id, so the row and the voucher name each other; the row is written
  # once the voucher is posted.
  remeasurement_id = str(uuid4())
  try:
    async with session.begin_nested():
      entry = await posting_port.post_journal_entry(
        session,
        company_id,
        ctx.user_id,
        event=lambda: vacation_liability_remeasure.vacation_liability_remeasure_event(plan, remeasurement_id, posting_port.link_basis_columns("user_created")),
        input_={
          "fiscal_period_id": fiscal_period_id,
          "entry_date": as_of,
          "description": remeasure_description(as_of),
          "source_type": "salary_payment",
          "source_id": remeasurement_id,
          "lines": plan["lines"],
        },
      )
  except Exception as err:
    # The engine's own refusal (a lock set meanwhile, an inactive account) reaches the door verbatim.
    return failure("VACATION_LIABILITY_RECONCILE_FAILED", error=err)

  warnings: list[dict[str, str]] = []
  stored = await insert_returning(
    session,
    "vacation_liability_remeasurements",
    {
      "id": remeasurement_id,
      "company_id": str(company_id),
      "as_of_date": as_of,
      "kind": kind,
      "salary_run_id": None,
      "journal_entry_id": str(entry["id"]),
      "report": vacation_liability_remeasure.frozen_remeasure_report(plan),
    },
    returning="id",
  )
  if stored.error is not None:
    # The verifikat is posted and stands; only its stored calculation is missing. The next remeasurement still lands on
    # the computed total.
    ctx.log.error("vacation liability remeasurement posted but its calculation was not stored", error=db_message(stored.error), journalEntryId=str(entry["id"]))
    warnings.append(
      {
        "code": "VACATION_LIABILITY_REPORT_NOT_STORED",
        "message_sv": "Verifikatet är bokfört, men beräkningen bakom det kunde inte sparas. " + "Ta ut Semesterskuld-rapporten per samma datum som underlag.",
        "message_en": "The voucher is posted, but the calculation behind it could not be stored. "
        + "Export the Semesterskuld report as of the same date as its underlag.",
      }
    )

  return OperationOutcome(
    ok=True,
    data={
      **result,
      "adjusted": True,
      "journal_entry_id": str(entry["id"]),
      "voucher_series": entry.get("voucher_series"),
      "voucher_number": entry.get("voucher_number"),
    },
    warnings=warnings,
  )


async def read_vacation_liability_method(session: AsyncSession, company_id: Any) -> VacationLiabilityMethod:
  """The company's current booking method."""
  read = await select_rows(session, "company_settings", {"company_id": company_id}, columns="salary_vacation_liability_method")
  if read.error is not None:
    raise db_error(read.error)
  row = next(iter(json_rows(read)), None)
  return vacation_liability_method_from(row["salary_vacation_liability_method"] if row else None)


async def set_vacation_liability_method(ctx: OperationContext, method: VacationLiabilityMethod, *, dry_run: bool) -> OperationOutcome:
  """Change the booking method. To 'remeasure': the catch-up remeasurement as of today is booked first (a dry run previews
  it, refusals as for reconcile_vacation_liability), then the method changes, so the books and the setting never disagree
  for longer than one failed write. Runs calculated from then on book the difference at every run; a run calculated before
  keeps the accrual it was calculated with until it is recalculated. To 'accrual': only the setting changes; the next
  semesterårsavslut trues the accruals up as before.

  `data`: method, previous_method and catch_up (the catch-up remeasurement, when switching to 'remeasure' booked one)."""
  try:
    current = await read_vacation_liability_method(ctx.session, ctx.company_id)
  except Exception as err:
    return failure("VACATION_LIABILITY_RECONCILE_FAILED", error=err)

  catch_up: Any = None
  if method == "remeasure" and current != "remeasure":
    reconciled = await reconcile_vacation_liability(ctx, today_iso_stockholm(), kind="method_switch", dry_run=dry_run)
    if not reconciled.ok:
      return reconciled
    catch_up = reconciled.preview if reconciled.dry_run else reconciled.data
  answer = {"method": method, "previous_method": current, "catch_up": catch_up}
  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview=answer)

  if method != current:
    saved = await write_company_settings(ctx.session, ctx.user_id, ctx.company_id, {"salary_vacation_liability_method": method})
    if not saved.ok:
      return failure(saved.code or "UNKNOWN_ERROR", details=saved.details, message_sv=saved.message_sv, error=saved.error)
  return OperationOutcome(ok=True, data=answer)
