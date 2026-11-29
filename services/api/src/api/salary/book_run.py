"""Shared salary-run booking orchestration (port of src/lib/salary/book-run.ts, ported early by salary.api.01).

`book_paid_salary_run` is the booking core of POST /salary/runs/{id}/book: load the paid run and roster, book a
nollkörning without vouchers (the engine forbids zero vouchers), otherwise post 1-4 verifikationer through
create_salary_run_entries, advance paid -> booked, emit salary_run.booked and sync the vacation ledger (non-fatal).
`advance_and_book_salary_run` is the pending-operation executor path (MCP gnubok_book_salary_run): the staged
operation's approval is the authorization, so it walks a calculated run through review/approved/paid first.

Bookkeeping-engine errors and SalaryRunPartiallyBookedError raise out of both: callers map them.

Booking claim (accounted#3251): every booking claims the run first (one conditional UPDATE, the port of the
claim_salary_run_booking RPC). Only the claim holder posts and flips the run to booked; a holder that fails releases
the claim.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.events.bus import event_bus
from api.events.types import SalaryRunApproved, SalaryRunBooked, event
from api.money import js_math_round, to_double
from api.salary.expense_claim_lines import assert_linked_expense_claims_open, roster_has_linked_expense_claims, settle_expense_claims_for_booked_run
from api.salary.payment.bank_account import employee_bank_details_remark
from api.salary.payment.effective_net import effective_net_payout_double
from api.salary.rows import attempt, db_message, json_row, json_rows, update_returning
from api.salary.salary_entries import create_salary_run_entries, salary_run_data_from_rows
from api.salary.vacation_ledger import sync_vacation_ledger_for_employees
from api.salary.ytd import refresh_run_ytd

BookRunResult = dict[str, Any]


def _iso_now() -> str:
  now = datetime.now(UTC)
  return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _failure(code: str, *, details: Any = None, db_error: Any = None) -> BookRunResult:
  out: BookRunResult = {"ok": False, "code": code}
  if details is not None:
    out["details"] = details
  if db_error is not None:
    out["dbError"] = db_error
  return out


async def _load_roster(session: AsyncSession, company_id: Any, salary_run_id: str) -> BookRunResult:
  """The roster with the employee columns the booking and the executor read, and every row's line items."""
  result = await attempt(
    session,
    """
      SELECT to_jsonb(sre) || jsonb_build_object(
        'employee', (SELECT jsonb_build_object('first_name', e.first_name, 'last_name', e.last_name,
                       'employment_type', e.employment_type, 'default_dimensions', e.default_dimensions,
                       'f_skatt_status', e.f_skatt_status, 'clearing_number', e.clearing_number,
                       'bank_account_number', e.bank_account_number, 'email', e.email)
                     FROM employees e WHERE e.id = sre.employee_id),
        'line_items', coalesce((SELECT jsonb_agg(to_jsonb(li) ORDER BY li.ctid) FROM salary_line_items li
                                WHERE li.salary_run_employee_id = sre.id), '[]'::jsonb)
      ) AS row
      FROM salary_run_employees sre
      WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c
      ORDER BY sre.created_at, sre.ctid
    """,
    {"id": salary_run_id, "c": company_id},
  )
  if result.error is not None:
    return _failure("SALARY_RUN_BOOK_FAILED", db_error=result.error)
  return {"ok": True, "data": [r["row"] for r in json_rows(result)]}


async def claim_salary_run_booking(session: AsyncSession, company_id: Any, salary_run_id: str) -> dict[str, Any]:
  """Claim a paid run for this call before anything is posted: {ok, claimId}, or why not ('in_progress': a live
  booking holds it; 'not_paid' with currentStatus; 'db_error'). A claim older than 15 minutes, without a timestamp or
  stamped in the future is stale and is taken over."""
  claimed = await attempt(
    session,
    """
      UPDATE public.salary_runs
         SET booking_claim_id = gen_random_uuid(), booking_claimed_at = clock_timestamp()
       WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND status = 'paid'
         AND (booking_claim_id IS NULL OR booking_claimed_at IS NULL
              OR booking_claimed_at < clock_timestamp() - interval '15 minutes'
              OR booking_claimed_at > clock_timestamp())
      RETURNING booking_claim_id::text AS claim_id
    """,
    {"id": salary_run_id, "c": company_id},
  )
  if claimed.error is not None:
    return {"ok": False, "reason": "db_error", "dbError": claimed.error}
  claim_id = claimed.rows[0]["claim_id"] if claimed.rows else None
  if isinstance(claim_id, str) and claim_id:
    return {"ok": True, "claimId": claim_id}

  current = await attempt(
    session, "SELECT status FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": salary_run_id, "c": company_id}
  )
  if current.error is not None:
    return {"ok": False, "reason": "db_error", "dbError": current.error}
  current_status = current.rows[0]["status"] if len(current.rows) == 1 else None
  if current_status == "paid":
    return {"ok": False, "reason": "in_progress"}
  return {"ok": False, "reason": "not_paid", "currentStatus": current_status}


async def release_salary_run_booking(session: AsyncSession, company_id: Any, salary_run_id: str, claim_id: str, log: Any) -> None:
  """Hand the run back after a booking that did not reach 'booked', conditional on the token. Never raises: a claim
  that stays behind expires on its own."""
  try:
    released = await update_returning(
      session,
      "salary_runs",
      {"booking_claim_id": None, "booking_claimed_at": None},
      {"id": salary_run_id, "company_id": company_id, "booking_claim_id": claim_id},
      returning="id",
    )
    if released.error is not None:
      log.warning("salary run booking claim not released; it expires on its own", salaryRunId=salary_run_id, message=db_message(released.error))
  except Exception as err:
    log.warning("salary run booking claim not released; it expires on its own", salaryRunId=salary_run_id, message=str(err))


async def mark_claimed_run_booked(
  session: AsyncSession, args: dict[str, Any], claim_id: str, vouchers: dict[str, Any] | None, columns: str = "*"
) -> BookRunResult:
  """paid -> booked for the claim holder, recording the posted vouchers (none for a nollkörning) and clearing the
  claim in the same statement. Zero rows updated means the claim was lost: an error, never a success."""
  company_id, salary_run_id, log = args["company_id"], args["salary_run_id"], args["log"]
  entry_ids: list[str] = []
  updates: dict[str, Any] = {
    "status": "booked",
    "booked_at": _iso_now(),
    "booked_by": str(args["user_id"]),
    "booking_claim_id": None,
    "booking_claimed_at": None,
  }
  if vouchers:
    updates["salary_entry_id"] = vouchers["salaryEntry"]["id"]
    entry_ids.append(vouchers["salaryEntry"]["id"])
    for slot, column in (("avgifterEntry", "avgifter_entry_id"), ("vacationEntry", "vacation_entry_id"), ("pensionEntry", "pension_entry_id")):
      if vouchers.get(slot):
        updates[column] = vouchers[slot]["id"]
        entry_ids.append(vouchers[slot]["id"])

  booked = await update_returning(
    session,
    "salary_runs",
    updates,
    {"id": salary_run_id, "company_id": company_id, "status": "paid", "booking_claim_id": claim_id},
    returning=columns,
  )
  if booked.error is not None:
    log.error(
      "salary run status flip to booked failed", salaryRunId=salary_run_id, companyId=str(company_id), entryIds=entry_ids, error=db_message(booked.error)
    )
    return _failure("SALARY_RUN_BOOK_FAILED", db_error=booked.error)
  if len(booked.rows) != 1:
    log.error(
      "salary run booking claim lost before the status flip: posted vouchers are not linked to the run",
      salaryRunId=salary_run_id,
      companyId=str(company_id),
      entryIds=entry_ids,
    )
    return _failure("SALARY_RUN_BOOK_FAILED", details={"reason": "booking_claim_lost", "entry_ids": entry_ids})
  return {"ok": True, "data": {"run": json_row(booked.rows[0]), "entryIds": entry_ids}}


def _booking_claim_refusal(refusal: dict[str, Any]) -> BookRunResult:
  if refusal["reason"] == "db_error":
    return _failure("SALARY_RUN_BOOK_FAILED", db_error=refusal["dbError"])
  if refusal["reason"] == "in_progress":
    return _failure("SALARY_RUN_BOOKING_IN_PROGRESS")
  if refusal["currentStatus"] == "booked":
    return _failure("SALARY_RUN_ALREADY_BOOKED")
  if refusal["currentStatus"] is None:
    return _failure("SALARY_RUN_NOT_FOUND")
  return _failure("SALARY_RUN_BOOK_NOT_PAID", details={"current_status": refusal["currentStatus"]})


async def _book_loaded_run(session: AsyncSession, args: dict[str, Any], run: dict[str, Any], roster: list[dict[str, Any]]) -> BookRunResult:
  # Claim first, before the YTD refresh, the utlägg check, the nollkörning branch and the posting.
  claim = await claim_salary_run_booking(session, args["company_id"], args["salary_run_id"])
  if not claim["ok"]:
    return _booking_claim_refusal(claim)

  result: BookRunResult | None = None
  try:
    result = await _book_claimed_run(session, args, claim["claimId"], run, roster)
    return result
  finally:
    # A booked run's flip already cleared the claim; anything else hands the run back so a retry can start at once.
    if not (result and result["ok"]):
      await release_salary_run_booking(session, args["company_id"], args["salary_run_id"], claim["claimId"], args["log"])


def _cents(value: Any) -> float:
  return js_math_round(to_double(value if value is not None else 0) * 100)


async def _book_claimed_run(session: AsyncSession, args: dict[str, Any], claim_id: str, run: dict[str, Any], roster: list[dict[str, Any]]) -> BookRunResult:
  company_id, user_id, salary_run_id, log = args["company_id"], args["user_id"], args["salary_run_id"], args["log"]
  # The payslip's Ackumulerat snapshot is refreshed before the flip. Non-fatal: YTD never reaches a verifikation.
  ytd = await refresh_run_ytd(session, company_id=company_id, salary_run_id=salary_run_id)
  if not ytd["ok"]:
    log.warning("YTD refresh failed before booking", salaryRunId=salary_run_id, message=ytd["message"])

  # Utlägg repaid with this salary (#2331): every linked claim must still be open BEFORE anything is posted.
  claims_check = await assert_linked_expense_claims_open(session, company_id, roster)
  if not claims_check["ok"]:
    return _failure(claims_check["code"], details=claims_check["details"])

  # Nollkörning: nothing to post (the engine forbids zero vouchers), so the run just advances to booked. The net is
  # part of the test: a run that only repays utlägg has gross 0 but a payout.
  nothing_to_book = all(_cents(run.get(column)) == 0 for column in ("total_gross", "total_tax", "total_net", "total_avgifter", "total_vacation_accrual"))
  employee_ids = [sre["employee_id"] for sre in roster]
  if nothing_to_book:
    flipped = await mark_claimed_run_booked(session, args, claim_id, None)
    if not flipped["ok"]:
      return flipped
    await event_bus.emit(event(SalaryRunBooked(salary_run_id=salary_run_id, entry_ids=[], user_id=str(user_id), company_id=str(company_id))), session=session)
    noll_sync = await sync_vacation_ledger_for_employees(session, company_id, employee_ids)
    if not noll_sync["ok"]:
      log.warning("vacation ledger sync failed after nollkörning booking", message=noll_sync.get("message"))
    log.info("salary run booked as nollkörning (no journal entries)", salaryRunId=salary_run_id)
    return {"ok": True, "data": {"run": flipped["data"]["run"], "entryIds": [], "nollkorning": True}}

  # Rows -> engine input through the mapper the journal preview uses, so the approved voucher is the one that posts.
  vouchers = await create_salary_run_entries(session, company_id, user_id, salary_run_data_from_rows(run, roster))

  flipped = await mark_claimed_run_booked(session, args, claim_id, vouchers)
  if not flipped["ok"]:
    return flipped
  booked_run, entry_ids = flipped["data"]["run"], flipped["data"]["entryIds"]

  # The claims behind the repaid utlägg are marked paid against the salary verifikat. The run is booked by now, so a
  # failure is logged loudly and the idempotent settle can be re-run by an operator.
  if roster_has_linked_expense_claims(roster):
    settled = await settle_expense_claims_for_booked_run(session, company_id=company_id, user_id=user_id, salary_run_id=salary_run_id)
    if settled["ok"]:
      log.info(
        "expense claims settled via salary run",
        salaryRunId=salary_run_id,
        claimCount=settled["data"]["claim_count"],
        alreadySettled=settled["data"]["already_settled"],
        totalSek=settled["data"]["total_sek"],
      )
    else:
      log.error(
        "expense claims NOT settled after salary booking: run is booked with a 2820 debit but the claims are still open; "
        + "re-run settle_expense_claims_via_salary_run",
        salaryRunId=salary_run_id,
        companyId=str(company_id),
        code=settled["code"],
        detail=settled.get("detail"),
      )

  await event_bus.emit(
    event(SalaryRunBooked(salary_run_id=salary_run_id, entry_ids=entry_ids, user_id=str(user_id), company_id=str(company_id))), session=session
  )
  ledger_sync = await sync_vacation_ledger_for_employees(session, company_id, employee_ids)
  if not ledger_sync["ok"]:
    log.warning("vacation ledger sync failed after booking", message=ledger_sync.get("message"))
  return {"ok": True, "data": {"run": booked_run, "entryIds": entry_ids, "nollkorning": False}}


async def book_paid_salary_run(session: AsyncSession, *, company_id: Any, user_id: Any, salary_run_id: str, log: Any) -> BookRunResult:
  """paid -> booked: the run must already be paid."""
  args = {"company_id": company_id, "user_id": user_id, "salary_run_id": salary_run_id, "log": log}
  run = await attempt(
    session,
    "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND status = 'paid'",
    {"id": salary_run_id, "c": company_id},
  )
  if run.error is not None or len(run.rows) != 1:
    return _failure("SALARY_RUN_NOT_CALCULATED", details={"reason": "must_be_paid_status"})
  roster = await _load_roster(session, company_id, salary_run_id)
  if not roster["ok"]:
    return roster
  return await _book_loaded_run(session, args, json_row(run.rows[0]), roster["data"])


async def _advance(session: AsyncSession, company_id: Any, salary_run_id: str, values: dict[str, Any], from_status: str) -> BookRunResult | None:
  advanced = await update_returning(session, "salary_runs", values, {"id": salary_run_id, "company_id": company_id, "status": from_status}, returning="id")
  if advanced.error is not None or len(advanced.rows) != 1:
    return _failure("SALARY_RUN_BOOK_FAILED", db_error=advanced.error)
  return None


async def advance_and_book_salary_run(session: AsyncSession, *, company_id: Any, user_id: Any, salary_run_id: str, log: Any) -> BookRunResult:
  """Walk a calculated run through review -> approved -> paid -> booked, with the dashboard routes' validations:
  every roster row must carry a calculation_breakdown (blocking); missing bank details for a positive payout, a
  missing email and unverified F-skatt are warnings."""
  args = {"company_id": company_id, "user_id": user_id, "salary_run_id": salary_run_id, "log": log}
  found = await attempt(
    session, "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": salary_run_id, "c": company_id}
  )
  if found.error is not None or len(found.rows) != 1:
    return _failure("SALARY_RUN_NOT_FOUND")
  run = json_row(found.rows[0])

  status = run["status"]
  if status == "booked":
    return _failure("SALARY_RUN_ALREADY_BOOKED")
  if status not in ("draft", "review", "approved", "paid"):
    return _failure("SALARY_RUN_BOOK_FAILED", details={"reason": f"unknown status: {status}"})

  roster_result = await _load_roster(session, company_id, salary_run_id)
  if not roster_result["ok"]:
    return roster_result
  roster: list[dict[str, Any]] = roster_result["data"]

  warnings: list[str] = []
  if status in ("draft", "review"):
    uncalculated = []
    for sre in roster:
      if sre.get("calculation_breakdown"):
        continue
      emp = sre.get("employee") or {}
      uncalculated.append(f"{emp.get('first_name') or ''} {emp.get('last_name') or ''}".strip() or sre["employee_id"])
    if uncalculated:
      return _failure("SALARY_RUN_NOT_CALCULATED", details={"employees": uncalculated})

    for sre in roster:
      emp = sre.get("employee")
      if not emp:
        continue
      name = f"{emp['first_name']} {emp['last_name']}"
      if emp.get("f_skatt_status") == "not_verified":
        warnings.append(f"{name}: F-skatt ej verifierad: 30% skatteavdrag och fulla avgifter tillämpas (f-skatt.md)")
      bank_remark = (
        employee_bank_details_remark(name, emp.get("clearing_number"), emp.get("bank_account_number")) if effective_net_payout_double(sre) > 0 else None
      )
      if bank_remark:
        warnings.append(bank_remark)
      if not emp.get("email"):
        warnings.append(f"{name}: E-post saknas, lönebesked kan inte skickas")

  if status == "draft":
    refused = await _advance(session, company_id, salary_run_id, {"status": "review"}, "draft")
    if refused:
      return refused
    status = "review"

  if status == "review":
    refused = await _advance(session, company_id, salary_run_id, {"status": "approved", "approved_by": str(user_id), "approved_at": _iso_now()}, "review")
    if refused:
      return refused
    await event_bus.emit(
      event(SalaryRunApproved(salary_run_id=salary_run_id, approved_by=str(user_id), user_id=str(user_id), company_id=str(company_id))), session=session
    )
    status = "approved"

  if status == "approved":
    refused = await _advance(session, company_id, salary_run_id, {"status": "paid", "paid_at": _iso_now()}, "approved")
    if refused:
      return refused

  booked = await _book_loaded_run(session, args, run, roster)
  if not booked["ok"]:
    return booked
  return {"ok": True, "data": {**booked["data"], "warnings": warnings}}
