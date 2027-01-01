"""The approvals of payroll and the körjournal (from src/lib/pending-operations/commit.ts)."""

import re
from collections.abc import Awaitable, Mapping
from typing import Any
from uuid import uuid4

from api.agent.pending.commit.results import Approval, ExecutorResult, in_savepoint, log, message_sv, thrown_message
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.api_schemas.salary import OpeningBalancesBulkSchema
from api.common.js_error import is_number
from api.common.structured_errors import get_error_entry
from api.common.zod import safe_parse, zod_output
from api.expenses import mileage_service
from api.salary.absence import delete_absence_range, upsert_absence_range
from api.salary.agi.generate_declaration import AgiDeclarationResult, generate_agi_declaration
from api.salary.book_run import advance_and_book_salary_run
from api.salary.create_run import create_salary_run_with_employees
from api.salary.deviation_period import SalaryDeviationPeriodError
from api.salary.employee_commands import create_employee, update_employee
from api.salary.opening_balances import set_opening_balances_bulk
from api.salary.payslip_lines import update_payslip_line
from api.salary.register_locks import register_refusal_message_sv
from api.salary.run_employees import set_run_employee_salary
from api.salary.salary_entries import SalaryRunPartiallyBookedError
from api.salary.semesterberedning import commit_vacation_year_close as close_vacation_year
from api.salary.update_run import update_draft_salary_run


def _thrown(err: BaseException, fallback: str) -> ExecutorResult:
  return {"error": thrown_message(err) or fallback, "status": 500}


def _registered(code: str, error: str, *, otherwise: int = 500) -> ExecutorResult:
  entry = get_error_entry(code)
  return {"error": error, "status": entry.http_status if entry else otherwise}


async def _run(approval: Approval, work: Awaitable[dict[str, Any]], said: str, fallback: str) -> tuple[dict[str, Any], ExecutorResult | None]:
  """(the service's data, the refusal): a refusal is the registry's Swedish text or `<said>: <code>`, with no errorCode."""
  try:
    result = await in_savepoint(approval, work)
  except Exception as err:
    return {}, _thrown(err, fallback)
  if not result["ok"]:
    return {}, _registered(result["code"], message_sv(result["code"], f"{said}: {result['code']}"))
  return result["data"], None


def _is_integer(value: Any) -> bool:
  return is_number(value) and value == int(value)


async def commit_create_salary_run(approval: Approval) -> ExecutorResult:
  """The avvikelseperiod and the series are what the approver saw at staging; absent on an older operation, the company's settings decide."""
  params = approval.params
  year, month, payment_date = params.get("period_year"), params.get("period_month"), params.get("payment_date")
  series = params.get("voucher_series")
  if not _is_integer(year) or not _is_integer(month) or not isinstance(payment_date, str):
    return {"error": "period_year, period_month, payment_date are required", "status": 400}
  try:
    created = await in_savepoint(
      approval,
      create_salary_run_with_employees(
        approval.session,
        approval.company_id,
        approval.user_id,
        period_year=int(year),
        period_month=int(month),
        payment_date=payment_date,
        deviation_period_start=params.get("deviation_period_start"),
        deviation_period_end=params.get("deviation_period_end"),
        voucher_series=series if isinstance(series, str) and re.fullmatch(r"[A-Z]", series) else None,
      ),
    )
  except SalaryDeviationPeriodError as err:
    return {"error": thrown_message(err), "status": 409 if err.code == "SALARY_RUN_DEVIATION_PERIOD_OVERLAP" else 400}
  except Exception as err:
    return _thrown(err, "Failed to create salary run")
  window = created.deviation_window
  return {
    "data": {
      "salary_run_id": created.run["id"],
      "employee_count": created.employee_count,
      "period": f"{int(year)}-{int(month):02d}",
      "deviation_period_start": window["start"],
      "deviation_period_end": window["end"],
    }
  }


async def commit_log_mileage_trip(approval: Approval) -> ExecutorResult:
  params = approval.params
  trip_input = {
    **{name: params.get(name) for name in ("trip_date", "vehicle_type", "odometer_start", "odometer_end", "distance_km")},
    **{name: params.get(name) for name in ("from_location", "to_location", "purpose")},
    **{name: params.get(name) or None for name in ("vehicle_registration", "visited", "employee_id", "notes")},
    "is_round_trip": params.get("is_round_trip") is True,
    "created_via": "mcp",
  }
  try:
    trip = await in_savepoint(approval, mileage_service.create_trip(approval.session, approval.company_id, approval.user_id, trip_input))
  except Exception as err:
    message = thrown_message(err) or "Failed to log mileage trip"
    # Permanent for these params: 400, so the agent fixes the arguments instead of retrying blindly.
    return {"error": message, "status": 400 if re.search("registreringsnummer|hittades inte", message, re.IGNORECASE) else 500}
  return {
    "data": {
      "mileage_trip_id": trip["id"],
      "trip_date": trip["trip_date"],
      "distance_km": trip["distance_km"],
      "status": trip["status"],
    }
  }


def _mileage_refusal(result: mileage_service.BookMileageResult) -> ExecutorResult:
  match result.code:
    case "NO_TRIPS":
      return {"error": "No unbooked trips in the selected period", "status": 400}
    case "MIXED_EMPLOYEES":
      return {"error": "The period spans several employees; book per employee via employee_id", "status": 400}
    case "PERIOD_NOT_OPEN":
      return {"error": "The entry date falls in a closed or locked period", "status": 400}
    case "COUNTER_ACCOUNT_NOT_ALLOWED":
      return {"error": f"counter_account must be {' or '.join(result.allowed)} for these trips; stage it again", "status": 400}
    case "TRIPS_CHANGED" | "CLAIM_LOST":
      return {"error": "The körjournal changed since this booking was staged; stage it again to get a fresh preview", "status": 409}
    case _:
      return {
        "error": f"Voucher {result.journal_entry_id} was created but trips could not all be linked; review the körjournal before booking again",
        "status": 500,
      }


async def commit_book_mileage_period(approval: Approval) -> ExecutorResult:
  """The staging froze the trip set: what was previewed is exactly what may be booked."""
  params = approval.params
  trip_ids = params.get("trip_ids")
  try:
    result = await in_savepoint(
      approval,
      mileage_service.book_mileage_period(
        approval.session,
        approval.company_id,
        approval.user_id,
        from_=params["from"],
        to=params["to"],
        entry_date=params["entry_date"],
        counter_account=params.get("counter_account") or None,
        employee_id=params.get("employee_id") or None,
        created_via="mcp",
        expected_trip_ids=trip_ids if isinstance(trip_ids, list) else None,
      ),
    )
  except Exception as err:
    return _thrown(err, "Failed to book mileage period")
  if not result.ok:
    return _mileage_refusal(result)
  return {
    "data": {
      "journal_entry_id": result.journal_entry_id,
      "voucher": format_voucher({"voucher_series": result.voucher_series, "voucher_number": result.voucher_number}),
      "trip_count": result.trip_count,
      "total_amount": result.total_amount,
      "summaries": result.summaries,
    }
  }


def _agi_refusal(result: AgiDeclarationResult) -> ExecutorResult:
  """What is missing (details.message), and where the contact details are set: the bare code left the agent guessing."""
  details: Mapping[str, Any] = result.details if isinstance(result.details, Mapping) else {}
  message, fields = details.get("message"), details.get("missing_fields")
  hint = (
    " Telefon och e-post sätts med gnubok_update_company_settings (sökbart via gnubok_search_tools) eller under Inställningar i webbappen; "
    + "organisationsnummer ändras under Inställningar i webbappen."
    if result.code == "AGI_INCOMPLETE_DATA"
    else ""
  )
  said = f": {message}" if isinstance(message, str) and message else ""
  refusal: ExecutorResult = {
    "error": f"AGI-generering misslyckades: {result.code}{said}{hint}",
    "errorCode": result.code or "",
    "status": result.status if result.status is not None else 500,
  }
  missing = [field for field in fields if isinstance(field, str)] if isinstance(fields, list) else []
  if missing:
    refusal["data"] = {"missing_fields": missing}
  return refusal


async def commit_generate_agi(approval: Approval) -> ExecutorResult:
  run_id = approval.params.get("salary_run_id")
  if not run_id:
    return {"error": "salary_run_id is required", "status": 400}
  try:
    result = await in_savepoint(
      approval,
      generate_agi_declaration(
        approval.session,
        company_id=approval.company_id,
        user_id=approval.user_id,
        user_email=None,
        salary_run_id=run_id,
        log=log,
        request_id=str(uuid4()),
      ),
    )
  except Exception as err:
    return _thrown(err, "Failed to generate AGI")
  if not result.ok:
    return _agi_refusal(result)
  return {
    "data": {
      "agi_declaration_id": result.agi_declaration_id,
      "period": f"{result.period_year}-{result.period_month:02d}",
      "employee_count": result.employee_count,
      "is_correction": result.is_correction,
      "download_url": f"/api/salary/runs/{run_id}/agi/xml",
    }
  }


async def commit_update_payslip_line(approval: Approval) -> ExecutorResult:
  params = approval.params
  run_id, line_id, patch = params.get("salary_run_id"), params.get("salary_line_item_id"), params.get("patch")
  if not run_id or not line_id or not patch:
    return {"error": "salary_run_id, salary_line_item_id and patch are required", "status": 400}
  data, refused = await _run(
    approval,
    update_payslip_line(approval.session, company_id=approval.company_id, salary_run_id=run_id, line_id=line_id, patch=patch),
    "Kunde inte uppdatera lönebeskedsraden",
    "Failed to update payslip line",
  )
  if refused:
    return refused
  return {
    "data": {
      "salary_line_item_id": line_id,
      "salary_run_id": run_id,
      **{name: data.get(name) for name in ("item_type", "description", "amount")},
    }
  }


async def commit_set_run_salary(approval: Approval) -> ExecutorResult:
  params = approval.params
  run_id, employee_id = params.get("salary_run_id"), params.get("employee_id")
  monthly, hours = params.get("monthly_salary"), params.get("hours_worked")
  if not run_id or not employee_id or is_number(monthly) == is_number(hours):
    return {"error": "salary_run_id, employee_id and exactly one of monthly_salary / hours_worked are required", "status": 400}
  given: dict[str, Any] = {"monthly_salary": monthly} if is_number(monthly) else {"hours_worked": hours}
  data, refused = await _run(
    approval,
    set_run_employee_salary(approval.session, company_id=approval.company_id, salary_run_id=run_id, employee_id=employee_id, **given),
    "Kunde inte sätta månadens lön",
    "Failed to set run salary",
  )
  if refused:
    return refused
  named = (
    "salary_run_employee_id",
    "employee_id",
    "previous_monthly_salary",
    "monthly_salary",
    "previous_hours_worked",
    "hours_worked",
  )
  return {"data": {"salary_run_id": run_id, **{name: data.get(name) for name in named}}}


async def commit_update_salary_run(approval: Approval) -> ExecutorResult:
  run_id, patch = approval.params.get("salary_run_id"), approval.params.get("patch")
  if not run_id or not isinstance(patch, dict):
    return {"error": "salary_run_id and patch are required", "status": 400}
  data, refused = await _run(
    approval,
    update_draft_salary_run(approval.session, company_id=approval.company_id, salary_run_id=run_id, patch=patch),
    "Kunde inte uppdatera lönekörningen",
    "Failed to update salary run",
  )
  return refused or {"data": {name: data.get(name) for name in ("salary_run_id", "payment_date", "voucher_series", "notes", "changes")}}


async def _employee_command(approval: Approval, work: Awaitable[dict[str, Any]], said: str, fallback: str, left_out: tuple[str, ...]) -> ExecutorResult:
  """The summary only: result_data is stored, and the row carries bank and contact details nobody reading the operation needs."""
  try:
    result = await in_savepoint(approval, work)
  except Exception as err:
    return _thrown(err, fallback)
  if not result["ok"]:
    code = result["code"]
    message = (result.get("details") or {}).get("message")
    return _registered(code, message if message is not None else message_sv(code, f"{said}: {code}"))
  return {"data": {name: value for name, value in result["data"].items() if name not in left_out}}


async def commit_create_employee(approval: Approval) -> ExecutorResult:
  return await _employee_command(
    approval,
    create_employee(approval.session, company_id=approval.company_id, user_id=approval.user_id, staged=approval.params),
    "Kunde inte skapa anställd",
    "Failed to create employee",
    ("row",),
  )


async def commit_update_employee(approval: Approval) -> ExecutorResult:
  employee_id, patch = approval.params.get("employee_id"), approval.params.get("patch")
  if not employee_id or patch is None:
    return {"error": "employee_id and patch are required", "status": 400}
  # The approver is who a kollektivavtal confirmation in the patch is attributed to in audit_log.
  return await _employee_command(
    approval,
    update_employee(approval.session, company_id=approval.company_id, employee_id=employee_id, patch=patch, user_id=approval.user_id),
    "Kunde inte uppdatera anställd",
    "Failed to update employee",
    ("row", "previous", "changes"),
  )


def _absence_refusal(result: Mapping[str, Any], said: str, **context: Any) -> ExecutorResult:
  """The sentence naming the run (its id included), the dates and the way out: the MCP caller only sees `error`, and needs the run's id to revert it
  or to carry a late day to it."""
  code = result["code"]
  log.error(f"{said}: commit failed", code=code, pgDetails=result.get("details"), **context)
  sentence = register_refusal_message_sv(code, result.get("details"), "api")
  refusal = _registered(code, sentence if sentence is not None else message_sv(code, f"{said}: {code}"))
  refusal["errorCode"] = code
  return refusal


async def commit_register_absence(approval: Approval) -> ExecutorResult:
  params = approval.params
  employee_id, from_, to, absence_type = (params.get(name) for name in ("employee_id", "from", "to", "absence_type"))
  if not employee_id or not from_ or not to or not absence_type:
    return {"error": "employee_id, from, to and absence_type are required", "status": 400}
  try:
    result = await in_savepoint(
      approval,
      upsert_absence_range(
        approval.session,
        company_id=approval.company_id,
        employee_id=employee_id,
        from_=from_,
        to=to,
        absence_type=absence_type,
        hours_per_day=params.get("hours_per_day"),
        notes=params.get("notes"),
        include_weekends=bool(params.get("include_weekends")),
        carried_to_run_id=params.get("carried_to_run_id"),
      ),
    )
  except Exception as err:
    return _thrown(err, "Failed to register absence")
  context = {"absenceType": absence_type, "from": from_, "to": to}
  if not result["ok"]:
    return _absence_refusal(result, "Kunde inte registrera frånvaron", employeeId=employee_id, **context)
  return {"data": {"employee_id": employee_id, "absence_type": absence_type, "from": from_, "to": to, "day_count": result["data"]["count"]}}


async def commit_delete_absence(approval: Approval) -> ExecutorResult:
  params = approval.params
  employee_id, from_, to, absence_type = (params.get(name) for name in ("employee_id", "from", "to", "absence_type"))
  if not employee_id or not from_ or not to:
    return {"error": "employee_id, from and to are required", "status": 400}
  try:
    result = await in_savepoint(
      approval,
      delete_absence_range(approval.session, company_id=approval.company_id, employee_id=employee_id, from_=from_, to=to, absence_type=absence_type or None),
    )
  except Exception as err:
    return _thrown(err, "Failed to delete absence")
  if not result["ok"]:
    return _absence_refusal(result, "Kunde inte ta bort frånvaron", employeeId=employee_id, **{"from": from_, "to": to})
  return {
    "data": {
      "employee_id": employee_id,
      "from": from_,
      "to": to,
      "absence_type": absence_type,
      "deleted_count": result["data"]["deleted_count"],
    }
  }


async def commit_book_salary_run(approval: Approval) -> ExecutorResult:
  run_id = approval.params.get("salary_run_id")
  if not run_id:
    return {"error": "salary_run_id is required", "status": 400}
  try:
    result = await in_savepoint(
      approval,
      advance_and_book_salary_run(
        approval.session,
        company_id=approval.company_id,
        user_id=approval.user_id,
        salary_run_id=run_id,
        log=log,
        # Staged after the user confirmed a payment date still ahead (crm#1216); refused otherwise.
        confirm_payment_date_ahead=approval.params.get("confirm_payment_date_ahead") is True,
      ),
    )
  except SalaryRunPartiallyBookedError as err:
    # The message names the vouchers to reverse first, and no retry succeeds until they are: not a 500.
    return {"error": thrown_message(err), "errorCode": err.code, "status": 409}
  except Exception as err:
    return _thrown(err, "Failed to book salary run")
  if not result["ok"]:
    return _booking_refusal(result)
  data = result["data"]
  run = data["run"]
  return {
    "data": {
      "salary_run_id": run_id,
      "status": run.get("status") or "booked",
      **({"period": f"{run['period_year']}-{run['period_month']:02d}"} if run.get("period_year") else {}),
      "journal_entry_ids": data["entryIds"],
      "nollkorning": data["nollkorning"],
      "warnings": data["warnings"],
    }
  }


def _booking_refusal(result: Mapping[str, Any]) -> ExecutorResult:
  code, details = result["code"], result.get("details") or {}
  detail = details.get("reason")
  if detail is None and isinstance(details.get("employees"), list):
    detail = f"Saknar beräkning: {', '.join(details['employees'])}"
  said = message_sv(code, f"Kunde inte bokföra lönekörningen: {code}")
  refusal = _registered(code, " ".join(part for part in (said, detail) if part))
  refusal["errorCode"] = code
  # Nothing was posted: wait and read the run again, and the operation stays for a later approval.
  if code == "SALARY_RUN_BOOKING_IN_PROGRESS":
    refusal["returnToPending"] = True
  return refusal


async def commit_set_employee_opening_balances(approval: Approval) -> ExecutorResult:
  items = approval.params.get("items")
  if not isinstance(items, list) or not items:
    return {"error": "items are required", "status": 400}
  parsed = safe_parse(OpeningBalancesBulkSchema, {"items": items})
  if not parsed.success:
    return {"error": "Ogiltiga ingående saldon i den godkända operationen", "status": 400}
  try:
    result = await in_savepoint(
      approval,
      set_opening_balances_bulk(approval.session, company_id=approval.company_id, user_id=approval.user_id, items=zod_output(parsed.data)["items"]),
    )
  except Exception as err:
    return _thrown(err, "Failed to set opening balances")
  if not result["ok"]:
    code, errors = result["code"], result.get("itemErrors")
    summary = None if errors is None else "; ".join(f"{e['employee_id']}: {e['message']}" for e in errors)
    return _registered(code, summary if summary is not None else message_sv(code, f"Kunde inte spara ingående saldon: {code}"), otherwise=400)
  data = result["data"]
  return {
    "data": {
      "employee_count": data["count"],
      "employee_opening_balances_ids": [row["employee_opening_balances_id"] for row in data["rows"]],
    }
  }


async def commit_vacation_year_close(approval: Approval) -> ExecutorResult:
  year_start = approval.params.get("vacation_year_start")
  if not year_start:
    return {"error": "vacation_year_start is required", "status": 400}
  data, refused = await _run(
    approval,
    close_vacation_year(
      approval.session,
      approval.company_id,
      approval.user_id,
      year_start,
      book_adjustment=approval.params.get("book_adjustment") is not False,
    ),
    "Semesterårsavslutet misslyckades",
    "Failed to close vacation year",
  )
  if refused:
    return refused
  report = data["report"]
  return {
    "data": {
      "vacation_year_closure_id": data["closure_id"],
      "adjustment_entry_id": data["adjustment_entry_id"],
      "vacation_year_start": year_start,
      "employee_count": len(report["rows"]),
      "drift_2920": report["sek"]["drift_2920"],
    }
  }
