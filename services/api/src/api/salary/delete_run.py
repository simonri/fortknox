"""The draft salary run's delete: the one guarded write behind the v1 DELETE and the dashboard DELETE (port of
src/lib/salary/delete-run.ts).

Only a draft can be deleted: past draft the run carries compliance weight and storno is the only correction path (BFL 5
kap). The status check before the write is advisory: the write itself is locked to status='draft' with every
journal-entry foreign key null, so a run that advanced (or got a verifikat attached) between the read and the delete is
refused instead of hard-deleted. The roster and its lines go by cascade. A payment file or AGI row still pointing at the
run blocks the delete through its foreign key; that error is returned raw so each surface keeps its own mapping.

Results are `{"ok": True, "data": {"id", "deleted"}}` or `{"ok": False, "code", "details"? | "error"?}`.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.salary.rows import attempt


async def delete_draft_salary_run(session: AsyncSession, *, company_id: Any, salary_run_id: str, dry_run: bool = False) -> dict[str, Any]:
  """`dry_run` runs the pre-flight only."""
  params = {"id": salary_run_id, "c": company_id}
  found = await attempt(session, "SELECT id, status FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", params)
  if found.error is not None:
    return {"ok": False, "code": "DB_ERROR", "error": found.error}
  if not found.rows:
    return {"ok": False, "code": "SALARY_RUN_NOT_FOUND"}
  status = found.rows[0]["status"]
  if status != "draft":
    return {"ok": False, "code": "SALARY_RUN_DELETE_NOT_DRAFT", "details": {"current_status": status}}
  done = {"ok": True, "data": {"id": salary_run_id, "deleted": True}}
  if dry_run:
    return done

  deleted = await attempt(
    session,
    "DELETE FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND status = 'draft' "
    + "AND salary_entry_id IS NULL AND avgifter_entry_id IS NULL AND vacation_entry_id IS NULL RETURNING id",
    params,
  )
  if deleted.error is not None:
    return {"ok": False, "code": "DB_ERROR", "error": deleted.error}
  if not deleted.rows:
    # The run left draft after the pre-flight, or a verifikat hangs on it. Nothing was deleted; the distinct code lets
    # an operator look for a misrouted verifikat rather than assume a race.
    return {"ok": False, "code": "SALARY_RUN_DELETE_HAS_JOURNAL_ENTRY", "details": {"reason": "fk_non_null_or_status_race"}}
  return done
