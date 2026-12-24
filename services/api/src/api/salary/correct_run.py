"""Salary-run correction (rättelsekörning), port of src/lib/salary/correct-run.ts at f55bc8614 (ported early by
salary.api.01, brought to the pin by salary.delta.06), shared by the dashboard route and the v1 verb.

Per BFL 5 kap 5 § a posted verifikation is never edited: the original run's entries get storno reversals through the
posting port (engine.reverse_entry) and a fresh draft run for the same period replaces it. Order: (1) load and check,
(2) storno salary, avgifter, vacation, pension in that order; an entry already reversed is skipped, and when someone
corrected it with storno + rättelse the posted rättelse is stornoed in its place, or the correction run would book the
period twice, (3) mark the original corrected, (4) revoke its payslip links, (5) insert the correction run, (6) copy
the roster and lines, every column but identity, timestamps, the parent link, the calculation proof and the utlägg
claim link, (7) sync the vacation ledger (non-fatal).

Failure states: a refused storno leaves the earlier ones live and the run booked (REVERSAL_FAILED; a retry skips
them). A failed insert in step 5 leaves the run corrected without a correction run, and calling again resumes there; a
failed copy in step 6 deletes the correction run, which is that same state.

The TS had no transaction around steps 2-6 (each storno its own committed verifikation). Here the request is one
transaction that commits whatever the route answers, so the failure states are the same; each storno runs in a
savepoint so a refused one leaves the earlier stornos and the session usable, as the separate commits did. The business
event a refused storno recorded goes with its savepoint, and the next storno records it again under the same key.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import posting_port
from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.posting_types import BusinessEventDraft
from api.bookkeeping.service import CannotReverseNonPostedError, EntryAlreadyReversedError
from api.common.dates import today_iso_stockholm
from api.common.port_stub import PortStub
from api.salary.account_mapping import is_cached_default_account
from api.salary.payslips.links import revoke_links_for_run
from api.salary.rows import DbResult, attempt, db_message, insert_many_returning, insert_returning, json_row, json_rows, sqlstate
from api.salary.vacation_ledger import sync_vacation_ledger_for_employees

UNIQUE_VIOLATION = "23505"
# Deepest rättelse-of-a-rättelse chain followed; real chains are one or two long.
MAX_RATTELSE_DEPTH = 10


@dataclass
class CorrectSalaryRunResult:
  ok: bool
  code: str | None = None
  dry_run: bool = False
  details: dict[str, Any] = field(default_factory=dict)
  stage: str | None = None
  error: Any = None
  preview: dict[str, Any] | None = None
  original_run_id: str | None = None
  correction_run: dict[str, Any] | None = None
  reversed_entry_ids: list[str] = field(default_factory=list)
  stamped_at: str | None = None
  warnings: list[str] = field(default_factory=list)


def _entry_ids_of(run: dict[str, Any]) -> list[str]:
  return [str(run[k]) for k in ("salary_entry_id", "avgifter_entry_id", "vacation_entry_id", "pension_entry_id") if run.get(k)]


def salary_run_correction_business_event(run_id: str, occurred_on: str, link_basis: LinkBasisColumns) -> BusinessEventDraft:
  """The business event of a run's correction (kind ledger.storno, role reversal): ONE event for the stornos of every
  verifikat of the run, dated the day the correction is made. No party, amount or rule version: a storno mirrors the
  run's own lines, and the correction run records its own payroll.salary_paid event when it books. The idempotency key
  links every later storno of the run, in this call or in a retry, to that same event."""
  evidence = link_basis["link_evidence"]
  return {
    "kind": "ledger.storno",
    "occurredOn": occurred_on,
    "subject": {"type": "salary_run", "id": run_id},
    "evidence": {"link_basis": link_basis["link_basis"], "link_evidence": evidence},
    "pendingOperationId": (evidence or {}).get("pending_operation_id"),
    "jurisdiction": "SE",
    "idempotencyKey": f"ledger.storno:salary_run:{run_id}",
  }


async def _entry_statuses(session: AsyncSession, company_id: Any, column: str, ids: list[str]) -> DbResult:
  return await attempt(
    session,
    f"SELECT id::text AS id, status FROM journal_entries WHERE company_id = :c AND {column} = ANY(CAST(:ids AS uuid[])) ORDER BY created_at, id",
    {"c": company_id, "ids": ids},
  )


async def _posted_rattelser_of(session: AsyncSession, company_id: Any, entry_id: str) -> tuple[list[str], Any]:
  """The posted rättelser that replace `entry_id`, and the read's error. storno + rättelse leaves the run pointing at
  the reversed original while the pay lives on in the rättelse (correction_of_id = the original); a rättelse can itself
  be corrected, so the chain is followed down to what is posted now."""
  posted: list[str] = []
  frontier = [entry_id]
  for _ in range(MAX_RATTELSE_DEPTH):
    if not frontier:
      break
    found = await _entry_statuses(session, company_id, "correction_of_id", frontier)
    if found.error is not None:
      return [], found.error
    posted += [r["id"] for r in found.rows if r["status"] == "posted"]
    frontier = [r["id"] for r in found.rows if r["status"] == "reversed"]
  return posted, None


def _is_already_reversed(err: Exception) -> bool:
  """Already reversed: by a concurrent call, an earlier attempt or a user's storno."""
  return isinstance(err, EntryAlreadyReversedError) or (isinstance(err, CannotReverseNonPostedError) and getattr(err, "currentStatus", None) == "reversed")


async def _entries_to_reverse(session: AsyncSession, company_id: Any, entry_ids: list[str]) -> tuple[list[str], Any]:
  """What the live call would storno, for the preview: each posted run entry, and for a reversed one the posted
  rättelser that replace it. Read-only."""
  if not entry_ids:
    return [], None
  found = await _entry_statuses(session, company_id, "id", entry_ids)
  if found.error is not None:
    return [], found.error
  status_by_id = {r["id"]: r["status"] for r in found.rows}
  ids: list[str] = []
  for entry_id in entry_ids:
    if status_by_id.get(entry_id) != "reversed":
      ids.append(entry_id)
      continue
    replacements, error = await _posted_rattelser_of(session, company_id, entry_id)
    if error is not None:
      return [], error
    ids += replacements
  return ids, None


def _copy_columns(row: dict[str, Any], *omit: str) -> dict[str, Any]:
  """`row` without its own identity and timestamps and without `omit`. Everything else is copied as it is, so a column
  added to the table later survives the correction without anyone remembering to list it here."""
  return {k: v for k, v in row.items() if k not in {"id", "created_at", "updated_at", *omit}}


async def _copy_roster(session: AsyncSession, company_id: Any, original_run_id: str, correction_run_id: str) -> tuple[list[dict[str, Any]], Any]:
  """Step 6: the original roster and every line onto the correction run, one bulk insert each, uncalculated; answers the
  roster and the first error. Line provenance (calculation_source, source_benefit_id, source_recurring_line_id) must
  survive: without it a recalculation treats the copied engine rows as manual pay and derives them a second time.

  Not carried: calculation_breakdown, the proof that the engine ran, which approve and book require; an account the
  original cached as a default (the correction books on the default resolved at its own booking); and
  source_expense_claim_id, which a partial unique index keeps on the original's line. The copied utlägg line still
  repays the amount on its 2820 account."""
  read = await attempt(
    session,
    """
      SELECT to_jsonb(sre) || jsonb_build_object(
          'employment_type', (SELECT e.employment_type FROM employees e WHERE e.id = sre.employee_id),
          'line_items', coalesce((SELECT jsonb_agg(to_jsonb(li) ORDER BY li.ctid)
             FROM salary_line_items li WHERE li.salary_run_employee_id = sre.id), '[]'::jsonb)) AS row
      FROM salary_run_employees sre
      WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c
      ORDER BY sre.created_at, sre.ctid
    """,
    {"id": original_run_id, "c": company_id},
  )
  if read.error is not None:
    return [], read.error
  roster = [r["row"] for r in json_rows(read)]
  if not roster:
    return roster, None

  copied = await insert_many_returning(
    session,
    "salary_run_employees",
    [
      {
        **_copy_columns(sre, "salary_run_id", "employment_type", "line_items", "calculation_breakdown"),
        "salary_run_id": correction_run_id,
        "company_id": str(company_id),
      }
      for sre in roster
    ],
    returning="id, employee_id",
  )
  if copied.error is not None:
    return [], copied.error

  # UNIQUE (salary_run_id, employee_id): one copied row per employee.
  copied_id_by_employee = {str(r["employee_id"]): str(r["id"]) for r in copied.rows}
  line_items: list[dict[str, Any]] = []
  for sre in roster:
    copied_id = copied_id_by_employee.get(sre["employee_id"])
    if not copied_id:
      return [], RuntimeError(f"employee {sre['employee_id']} was not copied to the correction run")
    employment_type = sre["employment_type"] or "employee"
    for li in sre["line_items"]:
      line = {
        **_copy_columns(li, "salary_run_employee_id"),
        "salary_run_employee_id": copied_id,
        "company_id": str(company_id),
        "source_expense_claim_id": None,
      }
      if is_cached_default_account(li["item_type"], li["account_number"], employment_type):
        line["account_number"] = None
      line_items.append(line)
  if not line_items:
    return roster, None
  lines = await insert_many_returning(session, "salary_line_items", line_items, returning="id")
  return (roster, None) if lines.error is None else ([], lines.error)


def _correction_notes(run: dict[str, Any]) -> str:
  return f"Korrigering av lönekörning {run['period_year']}-{int(run['period_month']):02d}"


def _now_iso() -> str:
  now = datetime.now(UTC)
  return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


async def correct_salary_run(session: AsyncSession, *, company_id: Any, user_id: Any, run_id: str, dry_run: bool = False) -> CorrectSalaryRunResult:
  loaded = await attempt(session, "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": run_id, "c": company_id})
  if loaded.error is not None:
    return CorrectSalaryRunResult(ok=False, code="DB_ERROR", stage="load_run", error=loaded.error)
  if not loaded.rows:
    return CorrectSalaryRunResult(ok=False, code="SALARY_RUN_NOT_FOUND")
  original = json_row(loaded.rows[0])

  # A run already `corrected` normally has its correction run; without one an earlier call reversed and flipped
  # but failed to insert the draft: resume at step 5.
  resume = False
  if original["status"] == "corrected":
    existing = await attempt(
      session,
      "SELECT id FROM salary_runs WHERE company_id = :c AND corrects_run_id = CAST(CAST(:id AS text) AS uuid) ORDER BY created_at DESC LIMIT 1",
      {"c": company_id, "id": run_id},
    )
    existing_id = str(existing.rows[0]["id"]) if existing.error is None and existing.rows else None
    if existing_id:
      return CorrectSalaryRunResult(
        ok=False,
        code="SALARY_RUN_ALREADY_CORRECTED",
        details={"current_status": original["status"], "correction_run_id": existing_id, "reason": "status_corrected"},
      )
    resume = True
  if not resume and original["status"] != "booked":
    return CorrectSalaryRunResult(ok=False, code="SALARY_RUN_CORRECT_NOT_BOOKED", details={"current_status": original["status"]})

  entry_ids = _entry_ids_of(original)
  window = {
    "period_year": original["period_year"],
    "period_month": original["period_month"],
    "payment_date": original["payment_date"],
    "voucher_series": original.get("voucher_series"),
    "deviation_period_start": original.get("deviation_period_start"),
    "deviation_period_end": original.get("deviation_period_end"),
  }

  if dry_run:
    # Reading the run's verifikat is part of loading the run.
    to_reverse, read_error = ([], None) if resume else await _entries_to_reverse(session, company_id, entry_ids)
    if read_error is not None:
      return CorrectSalaryRunResult(ok=False, code="DB_ERROR", stage="load_run", error=read_error)
    return CorrectSalaryRunResult(
      ok=True,
      dry_run=True,
      preview={
        "original_run": {"id": original["id"], "status": "corrected" if resume else "booked", **window},
        "entries_to_reverse": to_reverse,
        "correction_run": {**window, "status": "draft", "is_correction": True, "corrects_run_id": original["id"]},
      },
    )

  reversed_ids: list[str] = list(entry_ids) if resume else []
  warnings: list[str] = []
  stamped_at = _now_iso()
  if not resume:
    corrected_on = today_iso_stockholm()

    async def storno(entry_id: str) -> None:
      async with session.begin_nested():
        # The run's verifikat are reversed together here, so the salary run's reversal hook, which refuses a storno of
        # one of them alone, lets these through.
        await posting_port.reverse_journal_entry(
          session,
          company_id,
          user_id,
          entry_id=entry_id,
          options={"salaryRunCorrection": True},
          event=lambda: salary_run_correction_business_event(run_id, corrected_on, link_basis_columns("user_created")),
          role="reversal",
        )

    def reversal_failed(entry_id: str, err: Any, index: int) -> CorrectSalaryRunResult:
      return CorrectSalaryRunResult(
        ok=False,
        code="REVERSAL_FAILED",
        error=err,
        details={"entry_id": entry_id, "reversed_entry_ids": list(reversed_ids), "remaining_entry_ids": entry_ids[index + 1 :]},
      )

    for index, entry_id in enumerate(entry_ids):
      try:
        await storno(entry_id)
      except PortStub:
        raise
      except Exception as err:
        if not _is_already_reversed(err):
          return reversal_failed(entry_id, err, index)
      else:
        reversed_ids.append(entry_id)
        continue
      # Reversed by a concurrent call, by an earlier attempt that failed further down, or by a user's storno + rättelse.
      # In the last case the pay lives on in the rättelse, stornoed in the original's place; the others leave none.
      replacements, read_error = await _posted_rattelser_of(session, company_id, entry_id)
      if read_error is not None:
        return reversal_failed(entry_id, read_error, index)
      reversed_ids.append(entry_id)
      for replacement_id in replacements:
        try:
          await storno(replacement_id)
        except PortStub:
          raise
        except Exception as err:
          if not _is_already_reversed(err):
            return reversal_failed(replacement_id, err, index)
        reversed_ids.append(replacement_id)

    # The dashboard route never failed on this update: a failure is a warning, and the insert below then hits the
    # period index (period_conflict).
    marked = await attempt(
      session,
      "UPDATE salary_runs SET status = 'corrected' WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
      {"id": run_id, "c": company_id},
    )
    if marked.error is not None:
      warnings.append(f"original run status flip failed: {db_message(marked.error)}")

    await revoke_links_for_run(session, run_id)

  created = await insert_returning(
    session,
    "salary_runs",
    {
      "company_id": str(company_id),
      "user_id": str(user_id),
      "period_year": original["period_year"],
      "period_month": original["period_month"],
      "payment_date": original["payment_date"],
      # A correction re-reads the same calendar as the run it replaces.
      "deviation_period_start": original.get("deviation_period_start"),
      "deviation_period_end": original.get("deviation_period_end"),
      "voucher_series": original.get("voucher_series"),
      "is_correction": True,
      "corrects_run_id": original["id"],
      "notes": _correction_notes(original),
    },
  )
  if created.error is not None:
    if sqlstate(created.error) == UNIQUE_VIOLATION:
      return CorrectSalaryRunResult(
        ok=False,
        code="SALARY_RUN_ALREADY_CORRECTED",
        details={"current_status": "corrected", "correction_run_id": None, "reason": "period_conflict"},
      )
    return CorrectSalaryRunResult(ok=False, code="DB_ERROR", stage="insert_correction_run", error=created.error)
  correction_run = json_row(created.rows[0])

  # A correction draft missing employees or lines would be booked as if it were complete, so a failed copy removes the
  # run again and calling the verb again resumes at the insert.
  roster, copy_error = await _copy_roster(session, company_id, run_id, str(correction_run["id"]))
  if copy_error is not None:
    await attempt(session, "DELETE FROM salary_runs WHERE id = :id AND company_id = :c", {"id": UUID(str(correction_run["id"])), "c": company_id})
    return CorrectSalaryRunResult(ok=False, code="DB_ERROR", stage="copy_roster", error=copy_error)

  ledger = await sync_vacation_ledger_for_employees(session, company_id, [str(sre["employee_id"]) for sre in roster])
  if not ledger["ok"]:
    warnings.append(f"vacation ledger sync failed: {ledger['message']}")

  return CorrectSalaryRunResult(
    ok=True,
    original_run_id=str(original["id"]),
    correction_run=correction_run,
    reversed_entry_ids=reversed_ids,
    stamped_at=stamped_at,
    warnings=warnings,
  )
