"""Salary-run correction (rättelsekörning), port of src/lib/salary/correct-run.ts (ported early by salary.api.01),
shared by the dashboard route and the v1 verb.

Per BFL 5 kap 5 § a posted verifikation is never edited: the original run's entries get storno reversals through the
engine's reverse_entry and a fresh draft run for the same period replaces it. Order: (1) load and check, (2) storno
salary, avgifter, vacation, pension in that order, skipping one already reversed, (3) mark the original corrected,
(4) revoke its payslip links, (5) insert the correction run, (6) copy the roster and lines, (7) sync the vacation
ledger (non-fatal).

The TS had no transaction around steps 2-6 (each storno its own committed verifikation). Here the request is one
transaction that commits whatever the route answers, so the failure states are the same; each storno runs in a
savepoint so a refused one leaves the earlier stornos and the session usable, as the separate commits did.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine
from api.bookkeeping.service import CannotReverseNonPostedError, EntryAlreadyReversedError
from api.common.port_stub import PortStub
from api.salary.payslips.links import revoke_links_for_run
from api.salary.rows import attempt, db_message, insert_returning, json_row, json_rows, sqlstate
from api.salary.vacation_ledger import sync_vacation_ledger_for_employees

UNIQUE_VIOLATION = "23505"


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
    return CorrectSalaryRunResult(
      ok=True,
      dry_run=True,
      preview={
        "original_run": {"id": original["id"], "status": "corrected" if resume else "booked", **window},
        "entries_to_reverse": [] if resume else entry_ids,
        "correction_run": {**window, "status": "draft", "is_correction": True, "corrects_run_id": original["id"]},
      },
    )

  reversed_ids: list[str] = list(entry_ids) if resume else []
  warnings: list[str] = []
  stamped_at = _now_iso()
  if not resume:
    for index, entry_id in enumerate(entry_ids):
      try:
        async with session.begin_nested():
          await engine.reverse_entry(session, company_id, user_id, entry_id, salary_run_correction=True)
      except PortStub:
        raise
      except Exception as err:
        # Already reversed (a concurrent call, or an earlier attempt that failed further down): the outcome wanted.
        if isinstance(err, EntryAlreadyReversedError) or (isinstance(err, CannotReverseNonPostedError) and getattr(err, "currentStatus", None) == "reversed"):
          reversed_ids.append(entry_id)
          continue
        return CorrectSalaryRunResult(
          ok=False,
          code="REVERSAL_FAILED",
          error=err,
          details={"entry_id": entry_id, "reversed_entry_ids": list(reversed_ids), "remaining_entry_ids": entry_ids[index + 1 :]},
        )
      reversed_ids.append(entry_id)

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

  roster_result = await attempt(
    session,
    """
      SELECT to_jsonb(sre) || jsonb_build_object('line_items', coalesce((SELECT jsonb_agg(to_jsonb(li) ORDER BY li.ctid)
             FROM salary_line_items li WHERE li.salary_run_employee_id = sre.id), '[]'::jsonb)) AS row
      FROM salary_run_employees sre
      WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c
      ORDER BY sre.created_at, sre.ctid
    """,
    {"id": run_id, "c": company_id},
  )
  if roster_result.error is not None:
    warnings.append(f"roster copy skipped: {db_message(roster_result.error)}")
  roster = [r["row"] for r in json_rows(roster_result)] if roster_result.error is None else []

  for orig in roster:
    new_sre = await insert_returning(
      session,
      "salary_run_employees",
      {
        "salary_run_id": correction_run["id"],
        "employee_id": orig["employee_id"],
        "company_id": str(company_id),
        "employment_degree": orig.get("employment_degree"),
        "monthly_salary": orig.get("monthly_salary"),
        "salary_type": orig.get("salary_type"),
        "hours_worked": orig.get("hours_worked"),
        "tax_table_number": orig.get("tax_table_number"),
        "tax_column": orig.get("tax_column"),
      },
    )
    if new_sre.error is not None or len(new_sre.rows) != 1:
      warnings.append(f"employee {orig['employee_id']} was not copied to the correction run")
      continue
    new_id = str(new_sre.rows[0]["id"])
    for li in orig.get("line_items") or []:
      # Unchecked, as in the TS. Provenance survives the copy, so a recalculation does not derive the benefit and
      # recurring rows a second time.
      await insert_returning(
        session,
        "salary_line_items",
        {
          "salary_run_employee_id": new_id,
          "company_id": str(company_id),
          **{
            k: li.get(k)
            for k in (
              "item_type",
              "description",
              "quantity",
              "unit_price",
              "amount",
              "is_taxable",
              "is_avgift_basis",
              "is_vacation_basis",
              "is_gross_deduction",
              "is_net_deduction",
              "account_number",
              "sort_order",
            )
          },
          "source_benefit_id": li.get("source_benefit_id"),
          "source_recurring_line_id": li.get("source_recurring_line_id"),
        },
        returning="id",
      )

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
