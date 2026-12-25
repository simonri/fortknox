"""A storno of a booked salary run's verifikat (source_type salary_payment), refused on its own (port of
src/lib/salary/run-verifikat-reversal.ts).

reverse_entry (api.bookkeeping.engine) runs the check through the reversal hook list
(api.common.composition.reversal_hooks) before anything is written. A booked run is corrected with Korrigera lönekörning
(api.salary.correct_run): it reverses every verifikat of the run together, marks the run corrected and creates the
correction run for the period. A storno of one verifikat alone would leave the run booked, its payslips and AGI
standing, against pay the ledger no longer holds. The correction's own stornos pass the salary_run_correction option and
are let through by the hook list.

The run is the one the verifikat's source_id names (every run verifikat carries the run id), and only when the run is
booked and points at the verifikat: a voucher of an interrupted booking (the run still paid) is reversed as the booking
asks (SalaryRunPartiallyBookedError), and the semesterår and semesterlöneskuld verifikat that share the source type name
no run.

A rättelse of a run verifikat leaves the run naming the verifikat it corrected: the run's pointers do not move. The
storno of that correction is refused the same way, found by the verifikat it corrects, and only when that verifikat is
reversed. A correction moved out of a locked year leaves it posted, and its storno passes: Korrigera lönekörning cannot
reverse a verifikat there.
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.service import BookedSalaryRunStornoError
from api.salary.rows import db_message, json_rows, select_rows

_RUN_ENTRIES = ("salary_entry_id", "avgifter_entry_id", "vacation_entry_id", "pension_entry_id")


async def assert_salary_run_verifikat_reversible(session: AsyncSession, company_id: Any, entry: Mapping[str, Any]) -> None:
  """Raises BookedSalaryRunStornoError when the verifikat is one of a booked run's."""
  if not entry.get("source_id"):
    return
  read = await select_rows(session, "salary_runs", {"company_id": company_id, "id": entry["source_id"]}, columns=f"id, status, {', '.join(_RUN_ENTRIES)}")
  if read.error is not None:
    raise RuntimeError(f"salary run verifikat: run lookup failed: {db_message(read.error)}")
  runs = json_rows(read)
  if not runs or runs[0]["status"] != "booked":
    return
  if str(entry["id"]) in [runs[0][column] for column in _RUN_ENTRIES]:
    raise BookedSalaryRunStornoError(runs[0]["id"])


async def assert_corrected_salary_run_verifikat_reversible(session: AsyncSession, company_id: Any, corrected_original: Mapping[str, Any]) -> None:
  """The refusal for the storno of a correction of a run verifikat. `corrected_original` is the verifikat the correction
  corrects (ReversalHookContext.corrected_original), which the run still names."""
  if not corrected_original.get("source_id"):
    return
  read = await select_rows(session, "journal_entries", {"company_id": company_id, "id": corrected_original["id"]}, columns="status")
  if read.error is not None:
    raise RuntimeError(f"salary run verifikat: corrected verifikat lookup failed: {db_message(read.error)}")
  entries = json_rows(read)
  if not entries or entries[0]["status"] != "reversed":
    return
  await assert_salary_run_verifikat_reversible(session, company_id, corrected_original)
