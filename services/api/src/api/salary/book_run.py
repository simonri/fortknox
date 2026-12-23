"""Shared salary-run booking orchestration (port of src/lib/salary/book-run.ts, ported early by salary.api.01 and
brought to f55bc8614 by salary.delta.02 and .05).

`book_paid_salary_run` is the booking core of POST /salary/runs/{id}/book: load the paid run and roster, refuse a
payment date still ahead without the caller's confirmation (crm#1216) or in a locked period, book a nollkörning
without vouchers (the engine forbids zero vouchers), otherwise post 1-4 verifikationer through
create_salary_run_entries, advance paid -> booked, emit salary_run.booked and sync the vacation ledger (non-fatal).
`preview_paid_salary_run_booking` is its v1 dry run: the same refusals, nothing claimed or posted.
`advance_and_book_salary_run` is the pending-operation executor path (MCP gnubok_book_salary_run): the staged
operation's approval is the authorization, so it walks a calculated run through review/approved/paid first, under the
approval rules every door shares (approve_run), and back when its booking did not complete.

Bookkeeping-engine errors and SalaryRunPartiallyBookedError raise out of both: callers map them.

Booking claim (accounted#3251): every booking claims the run first (one conditional UPDATE, the port of the
claim_salary_run_booking RPC). Only the claim holder posts and flips the run to booked; a holder that fails releases
the claim.
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.events.bus import event_bus
from api.events.types import SalaryRunBooked, event
from api.money import js_math_round, to_double
from api.public_v1 import service as public_v1
from api.salary.approve_run import emit_run_approved, validate_run_for_approval
from api.salary.expense_claim_lines import assert_linked_expense_claims_open, roster_has_linked_expense_claims, settle_expense_claims_for_booked_run
from api.salary.payout_date import payment_date_ahead_refusal
from api.salary.rows import attempt, db_message, json_row, json_rows, update_returning
from api.salary.salary_entries import build_salary_run_entry_lines, create_salary_run_entries, salary_run_data_from_rows
from api.salary.vacation_ledger import sync_vacation_ledger_for_employees
from api.salary.vacation_liability_method import run_remeasures_vacation_liability
from api.salary.ytd import refresh_run_ytd

BookRunResult = dict[str, Any]
# Runs after the flip to 'booked' and before salary_run.booked is emitted: the MCP walk announces its approval here.
OnBooked = Callable[[], Awaitable[None]]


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
                       'employment_type', e.employment_type, 'personnel_category', e.personnel_category, 'default_dimensions', e.default_dimensions,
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
    # No salary voucher for a run whose only amounts are a förmånsvärde and its avgifter (crm#1596), no avgifter voucher
    # for a run without avgifter (utlägg only, F-skatt).
    for slot, column in (
      ("salaryEntry", "salary_entry_id"),
      ("avgifterEntry", "avgifter_entry_id"),
      ("vacationEntry", "vacation_entry_id"),
      ("pensionEntry", "pension_entry_id"),
    ):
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


async def _book_loaded_run(
  session: AsyncSession, args: dict[str, Any], run: dict[str, Any], roster: list[dict[str, Any]], on_booked: OnBooked | None = None
) -> BookRunResult:
  # Claim first, before the YTD refresh, the utlägg check, the nollkörning branch and the posting.
  claim = await claim_salary_run_booking(session, args["company_id"], args["salary_run_id"])
  if not claim["ok"]:
    return _booking_claim_refusal(claim)

  result: BookRunResult | None = None
  try:
    result = await _book_claimed_run(session, args, claim["claimId"], run, roster, on_booked)
    return result
  finally:
    # A booked run's flip already cleared the claim; anything else hands the run back so a retry can start at once.
    if not (result and result["ok"]):
      await release_salary_run_booking(session, args["company_id"], args["salary_run_id"], claim["claimId"], args["log"])


def _cents(value: Any) -> float:
  return js_math_round(to_double(value if value is not None else 0) * 100)


def is_nollkorning(run: dict[str, Any]) -> bool:
  """A run with no monetary effect posts nothing (the engine forbids zero vouchers): the AGI nolldeklaration is the
  only artefact of the period. The net is part of the test: a run that only repays utlägg has gross 0 but a payout."""
  return all(_cents(run.get(column)) == 0 for column in ("total_gross", "total_tax", "total_net", "total_avgifter", "total_vacation_accrual"))


async def _booking_period_refusal(session: AsyncSession, company_id: Any, run: dict[str, Any]) -> BookRunResult | None:
  """PERIOD_LOCKED before anything moves when the payment date, the date every verifikat of the run carries, is in a
  closed or locked period or behind the company lock date. The database triggers stay authoritative. A nollkörning
  posts nothing, so no period stands in its way."""
  if is_nollkorning(run):
    return None
  verdict = await public_v1.check_period_lock(session, company_id, run["payment_date"])
  if not verdict["locked"]:
    return None
  details = {"reason": verdict.get("reason"), "fiscal_period_id": verdict.get("fiscal_period_id"), "payment_date": run["payment_date"]}
  return _failure("PERIOD_LOCKED", details={k: v for k, v in details.items() if v is not None})


async def _stamp_personnel_categories(session: AsyncSession, company_id: Any, roster: list[dict[str, Any]]) -> BookRunResult | None:
  """Stamp every roster row with the personnel category this booking posts with (the employee's live one), before
  anything is posted: a later change of the category never rewrites a booked run. A failed stamp stops the booking."""
  ids_by_category: dict[str, list[str]] = {}
  for sre in roster:
    ids_by_category.setdefault((sre.get("employee") or {}).get("personnel_category") or "tjansteman", []).append(sre["id"])
  for category, ids in ids_by_category.items():
    stamped = await attempt(
      session,
      "UPDATE salary_run_employees SET personnel_category = :p WHERE id = ANY(CAST(CAST(:ids AS text[]) AS uuid[])) AND company_id = :c",
      {"p": category, "ids": ids, "c": company_id},
    )
    if stamped.error is not None:
      return _failure("SALARY_RUN_BOOK_FAILED", db_error=stamped.error)
  return None


async def _book_claimed_run(
  session: AsyncSession, args: dict[str, Any], claim_id: str, run: dict[str, Any], roster: list[dict[str, Any]], on_booked: OnBooked | None
) -> BookRunResult:
  company_id, user_id, salary_run_id, log = args["company_id"], args["user_id"], args["salary_run_id"], args["log"]
  # The payslip's Ackumulerat snapshot is refreshed before the flip. Non-fatal: YTD never reaches a verifikation.
  ytd = await refresh_run_ytd(session, company_id=company_id, salary_run_id=salary_run_id)
  if not ytd["ok"]:
    log.warning("YTD refresh failed before booking", salaryRunId=salary_run_id, message=ytd["message"])

  # Utlägg repaid with this salary (#2331): every linked claim must still be open BEFORE anything is posted.
  claims_check = await assert_linked_expense_claims_open(session, company_id, roster)
  if not claims_check["ok"]:
    return _failure(claims_check["code"], details=claims_check["details"])

  stamp_failure = await _stamp_personnel_categories(session, company_id, roster)
  if stamp_failure:
    return stamp_failure

  employee_ids = [sre["employee_id"] for sre in roster]
  if is_nollkorning(run):
    flipped = await mark_claimed_run_booked(session, args, claim_id, None)
    if not flipped["ok"]:
      return flipped
    if on_booked is not None:
      await on_booked()
    await event_bus.emit(event(SalaryRunBooked(salary_run_id=salary_run_id, entry_ids=[], user_id=str(user_id), company_id=str(company_id))), session=session)
    noll_sync = await sync_vacation_ledger_for_employees(session, company_id, employee_ids)
    if not noll_sync["ok"]:
      log.warning("vacation ledger sync failed after nollkörning booking", message=noll_sync.get("message"))
    log.info("salary run booked as nollkörning (no journal entries)", salaryRunId=salary_run_id)
    return {"ok": True, "data": {"run": flipped["data"]["run"], "entryIds": [], "nollkorning": True, "salaryVoucherNumber": None}}

  # Rows -> engine input through the mapper the journal preview uses, so the approved voucher is the one that posts.
  vouchers = await create_salary_run_entries(session, company_id, user_id, salary_run_data_from_rows(run, roster))

  flipped = await mark_claimed_run_booked(session, args, claim_id, vouchers)
  if not flipped["ok"]:
    return flipped
  booked_run, entry_ids = flipped["data"]["run"], flipped["data"]["entryIds"]
  if on_booked is not None:
    await on_booked()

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
  voucher_number = (vouchers.get("salaryEntry") or {}).get("voucher_number")
  return {
    "ok": True,
    "data": {
      "run": booked_run,
      "entryIds": entry_ids,
      "nollkorning": False,
      "salaryVoucherNumber": None if voucher_number is None else str(voucher_number),
    },
  }


async def _load_paid_run_for_booking(session: AsyncSession, company_id: Any, salary_run_id: str, confirm_payment_date_ahead: bool) -> BookRunResult:
  """The paid run and its roster, or why it cannot be booked: not found, not paid, a payment date still ahead without
  the confirmation, or one in a locked period. One read for every door that books a paid run, so they refuse alike."""
  found = await attempt(
    session, "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": salary_run_id, "c": company_id}
  )
  if found.error is not None:
    return _failure("SALARY_RUN_BOOK_FAILED", db_error=found.error)
  if not found.rows:
    return _failure("SALARY_RUN_NOT_FOUND")
  run = json_row(found.rows[0])
  if run["status"] != "paid":
    return _failure("SALARY_RUN_BOOK_NOT_PAID", details={"current_status": run["status"]})
  refusal = payment_date_ahead_refusal(run, confirm_payment_date_ahead) or await _booking_period_refusal(session, company_id, run)
  if refusal:
    return refusal
  roster = await _load_roster(session, company_id, salary_run_id)
  if not roster["ok"]:
    return roster
  return {"ok": True, "data": {"run": run, "roster": roster["data"]}}


async def book_paid_salary_run(
  session: AsyncSession, *, company_id: Any, user_id: Any, salary_run_id: str, log: Any, confirm_payment_date_ahead: bool = False
) -> BookRunResult:
  """paid -> booked: the dashboard book route and the v1 :book verb. The run must already be paid."""
  loaded = await _load_paid_run_for_booking(session, company_id, salary_run_id, confirm_payment_date_ahead)
  if not loaded["ok"]:
    return loaded
  args = {"company_id": company_id, "user_id": user_id, "salary_run_id": salary_run_id, "log": log}
  return await _book_loaded_run(session, args, loaded["data"]["run"], loaded["data"]["roster"])


async def preview_paid_salary_run_booking(
  session: AsyncSession, *, company_id: Any, salary_run_id: str, confirm_payment_date_ahead: bool = False
) -> BookRunResult:
  """What book_paid_salary_run would do, after the same refusals, without claiming the run or posting: the v1 dry run.
  Which verifikationer exist follows the booking's own mapper (overrides, F-skatt rows)."""
  loaded = await _load_paid_run_for_booking(session, company_id, salary_run_id, confirm_payment_date_ahead)
  if not loaded["ok"]:
    return loaded
  run, roster = loaded["data"]["run"], loaded["data"]["roster"]

  claims_check = await assert_linked_expense_claims_open(session, company_id, roster)
  if not claims_check["ok"]:
    return _failure(claims_check["code"], details=claims_check["details"])

  preview: dict[str, Any] = {"id": salary_run_id, "would_advance_status_from": "paid", "would_advance_status_to": "booked"}
  if is_nollkorning(run):
    note = "Nollkörning: the run has no amounts, so it is booked without journal entries; the AGI nolldeklaration is the only artefact for the period."
    return {"ok": True, "data": {**preview, "nollkorning": True, "would_post_entries": [], "note": note}}

  engine_input = salary_run_data_from_rows(run, roster)
  would_post: list[str] = []
  # The booking's own line builder decides, so a run whose only amount is a förmånsvärde previews no salary voucher
  # (crm#1596). The description and bank account name lines, they never add or drop one.
  if build_salary_run_entry_lines(engine_input, "", "")["salaryLines"]:
    would_post.append("salary (gross + tax withholding + net payment)")
  if any(_cents(employee["avgifter_amount"]) != 0 for employee in engine_input["employees"]):
    would_post.append("arbetsgivaravgifter")
  if run_remeasures_vacation_liability(run.get("calculation_params")):
    would_post.append("vacation liability remeasurement (semesterlöneskuld: computed at booking, as of the payment date)")
  elif any(sum(to_double(sre.get(column) or 0) for sre in roster) > 0 for column in ("vacation_accrual", "vacation_accrual_avgifter")):
    would_post.append("vacation accrual")
  if any(li["item_type"] == "gross_deduction_pension" and _cents(li["amount"]) != 0 for sre in roster for li in sre["line_items"]):
    would_post.append("pension provision and SLP")
  note = "A live call validates all 1-4 verifikationer before posting the first (createSalaryRunEntries). Voucher numbers are assigned at commit time."
  return {"ok": True, "data": {**preview, "nollkorning": False, "would_post_entries": would_post, "note": note}}


async def _advance(session: AsyncSession, company_id: Any, salary_run_id: str, values: dict[str, Any], from_status: str) -> BookRunResult | None:
  advanced = await update_returning(session, "salary_runs", values, {"id": salary_run_id, "company_id": company_id, "status": from_status}, returning="id")
  if advanced.error is not None or len(advanced.rows) != 1:
    return _failure("SALARY_RUN_BOOK_FAILED", db_error=advanced.error)
  return None


async def _restore_walked_run(session: AsyncSession, args: dict[str, Any], run: dict[str, Any], start_status: str) -> None:
  """Undo this call's own status walk when its booking did not complete, instead of leaving the run paid with no
  verifikat. Only while the ledger holds nothing of the run: one with a posted voucher stays paid, where the next
  booking adopts it. Conditional on paid and unclaimed, so it never undoes a concurrent booking. Never raises."""
  if start_status == "paid":
    return
  company_id, salary_run_id, log = args["company_id"], args["salary_run_id"], args["log"]
  try:
    posted = await attempt(
      session,
      "SELECT id FROM journal_entries WHERE company_id = :c AND source_type = 'salary_payment' AND source_id = CAST(CAST(:id AS text) AS uuid) "
      + "AND status IN ('posted', 'reversed') LIMIT 1",
      {"c": company_id, "id": salary_run_id},
    )
    if posted.error is not None or posted.rows:
      reason = "ledger read failed" if posted.error is not None else "the run has posted vouchers"
      log.warning("salary run left paid after a failed booking", salaryRunId=salary_run_id, reason=reason)
      return
    restore = {"status": start_status, "paid_at": run.get("paid_at")}
    if start_status in ("draft", "review"):
      restore |= {"approved_by": run.get("approved_by"), "approved_at": run.get("approved_at")}
    restored = await update_returning(
      session, "salary_runs", restore, {"id": salary_run_id, "company_id": company_id, "status": "paid", "booking_claim_id": None}, returning="id"
    )
    if restored.error is not None:
      log.warning("salary run left paid after a failed booking", salaryRunId=salary_run_id, message=db_message(restored.error))
  except Exception as err:
    log.warning("salary run left paid after a failed booking", salaryRunId=salary_run_id, message=str(err))


async def advance_and_book_salary_run(
  session: AsyncSession, *, company_id: Any, user_id: Any, salary_run_id: str, log: Any, confirm_payment_date_ahead: bool = False
) -> BookRunResult:
  """Walk a calculated run through review -> approved -> paid -> booked. The approval rules are
  validate_run_for_approval's: an uncalculated run or row is blocking; bank details, email and F-skatt are warnings,
  because the approval of the staged operation is the user's "Godkänn ändå". A payment date in a locked period, or an
  unconfirmed one still ahead, is refused before any status moves."""
  args = {"company_id": company_id, "user_id": user_id, "salary_run_id": salary_run_id, "log": log}
  found = await attempt(
    session, "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": salary_run_id, "c": company_id}
  )
  if found.error is not None or len(found.rows) != 1:
    return _failure("SALARY_RUN_NOT_FOUND")
  run = json_row(found.rows[0])

  status = start_status = run["status"]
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
    verdict = validate_run_for_approval(roster, run)
    if verdict.blocking:
      return _failure("SALARY_RUN_NOT_CALCULATED", details={"employees": verdict.uncalculated})
    warnings += [*verdict.bank_details, *verdict.warnings]

  refusal = payment_date_ahead_refusal(run, confirm_payment_date_ahead) or await _booking_period_refusal(session, company_id, run)
  if refusal:
    return refusal

  if status == "draft":
    refused = await _advance(session, company_id, salary_run_id, {"status": "review"}, "draft")
    if refused:
      return refused
    status = "review"

  if status == "review":
    refused = await _advance(session, company_id, salary_run_id, {"status": "approved", "approved_by": str(user_id), "approved_at": _iso_now()}, "review")
    if refused:
      return refused
    status = "approved"

  if status == "approved":
    refused = await _advance(session, company_id, salary_run_id, {"status": "paid", "paid_at": _iso_now()}, "approved")
    if refused:
      return refused

  # The approval is announced once the run it approved is booked: a booking that fails hands the run back, and an
  # approval event for a run back in review would be false.
  async def announce_approval() -> None:
    await emit_run_approved(session, company_id=company_id, user_id=user_id, salary_run_id=salary_run_id, log=log)

  try:
    booked = await _book_loaded_run(session, args, run, roster, announce_approval if start_status in ("draft", "review") else None)
  except Exception:
    await _restore_walked_run(session, args, run, start_status)
    raise
  if not booked["ok"]:
    await _restore_walked_run(session, args, run, start_status)
    return booked
  return {"ok": True, "data": {**booked["data"], "warnings": warnings}}
