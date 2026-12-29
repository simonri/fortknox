"""Undo or resume an SIE import as an operation outcome (port of src/lib/import/sie-job-action-service.ts), for the v1
operations imports.sie.undo and imports.sie.resume and the staged MCP tool gnubok_undo_sie_import. The dashboard's routes
call request_sie_job_action, which this wraps.

An undo never deletes a posted verifikat: it queues a batch storno, which the import worker carries out (BFL 5 kap 5 §).
Owner or admin only; a resume is also open to whoever ran the import. Both answer the job in its new state before the
ledger work is done. A dry run reads and checks, and never calls what changes anything."""

from collections.abc import Mapping
from typing import Any, Final, Literal
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.agent.service import require_company_admin
from api.common.user_facing import user_facing_code
from api.invoices.service import OperationOutcome
from api.sie import service
from api.sie.import_jobs import request_sie_job_action
from api.sie.job_contract import is_sie_job_unresolved

log = structlog.get_logger("sie-job-actions")

type SIEJobActionKind = Literal["undo", "resume"]

_ADMIN_MESSAGE: Final = "Endast ägare eller administratörer kan ångra en SIE-import."
_RESUME_MESSAGE: Final = "Endast den som startade importen, en ägare eller en administratör kan återuppta den."
_LIVE_CORRECTION: Final = "SIE undo requires review: an imported voucher has a live correction"

_JOB_COLUMNS: Final = (
  "id, job_state, job_kind, job_phase, user_id, execution_actor_id, fiscal_period_id, filename, fiscal_year_start::text, fiscal_year_end::text"
)


def _not_found() -> OperationOutcome:
  return OperationOutcome(ok=False, code="NOT_FOUND", details={"resource": "sie_import"})


def _failed(error: BaseException) -> OperationOutcome:
  return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error)


def _conflict(reason: str, message_sv: str | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code="SIE_IMPORT_ACTION_CONFLICT", details={"reason": reason}, message_sv=message_sv)


async def request_sie_import_action(
  session: AsyncSession, company_id: UUID, user_id: UUID, import_id: str, action: SIEJobActionKind, *, dry_run: bool = False
) -> OperationOutcome:
  """requestSIEImportAction: data `{import_id, action, state, phase, accepted}`, or a dry run's preview."""
  found = await attempt(
    session, f"SELECT {_JOB_COLUMNS} FROM sie_imports WHERE company_id = :c AND id = CAST(CAST(:i AS text) AS uuid)", {"c": company_id, "i": import_id}
  )
  if found.error is not None:
    return _failed(found.error)
  job = found.first
  if job is None:
    return _not_found()
  if not job["job_state"]:
    return OperationOutcome(ok=False, code="SIE_IMPORT_LEGACY_REVIEW_REQUIRED")
  if action == "undo" or user_id != (job["execution_actor_id"] or job["user_id"]):
    denied = await require_company_admin(session, user_id, company_id, _ADMIN_MESSAGE if action == "undo" else _RESUME_MESSAGE)
    if denied is not None:
      return denied
  if dry_run:
    return await _preview(session, company_id, job, action)

  try:
    result = await request_sie_job_action(session, company_id, user_id, import_id, action)
  except Exception as error:
    return _refusal(error, import_id, action)
  log.info("SIE job action requested", importId=import_id, action=action, state=result["job_state"], actor=str(user_id))
  accepted = {"import_id": str(result["id"]), "action": action, "state": result["job_state"], "phase": result.get("job_phase"), "accepted": True}
  return OperationOutcome(ok=True, data=accepted)


def _refusal(error: Exception, import_id: str, action: SIEJobActionKind) -> OperationOutcome:
  code, message = getattr(error, "code", None), str(error)
  match code:
    case "NOT_FOUND":
      return _not_found()
    case "SIE_IMPORT_LEGACY_REVIEW_REQUIRED" | "TRANSIENT_ERROR":
      return OperationOutcome(ok=False, code=code)
    case "DB_PERMISSION_DENIED":
      return OperationOutcome(ok=False, code="FORBIDDEN", message_sv=_ADMIN_MESSAGE, details={"required_roles": ["owner", "admin"]})
    case "SIE_IMPORT_PERIOD_LOCKED":
      # The database's own sentence: the locked range and what to unlock.
      return OperationOutcome(ok=False, code=code, message_sv=message)
    case "CONFLICT":
      return _conflict(message)
    case "SIE_IMPORT_HAS_LIVE_CORRECTION":
      # The documented code, with the sentence that names the verifikat when they could be read.
      return _conflict(_LIVE_CORRECTION, message if user_facing_code(error) else None)
  log.error("SIE job action failed", exc_info=error, importId=import_id, action=action)
  return _failed(error)


async def _undo_lock(session: AsyncSession, company_id: UUID, job: Mapping[str, Any]) -> OperationOutcome | None:
  """The lock the undo would be refused for: a closed or locked year, or a lock date on or after a storno's date."""
  try:
    refusal = await service.read_sie_undo_lock_refusal(session, company_id, job["id"])
  except Exception as error:
    return _failed(error)
  return OperationOutcome(ok=False, code="SIE_IMPORT_PERIOD_LOCKED", message_sv=refusal) if refusal else None


async def _preview(session: AsyncSession, company_id: UUID, job: Mapping[str, Any], action: SIEJobActionKind) -> OperationOutcome:
  """previewAction: the refusals that reads can answer, then what would happen."""
  state = job["job_state"]
  unresolved = is_sie_job_unresolved(state)
  preview = {"import_id": str(job["id"]), "action": action, "current_state": state}
  if action == "resume":
    # A resumed undo writes stornos, so the same locks refuse it.
    if unresolved and job["job_kind"] == "import" and job["job_phase"] == "undo":
      locked = await _undo_lock(session, company_id, job)
      if locked is not None:
        return locked
    note = "The run is re-queued from where it stopped." if unresolved else "The run is already finished; resume answers it unchanged."
    return OperationOutcome(ok=True, dry_run=True, preview={**preview, "would_change": unresolved, "note": note})

  if job["job_kind"] and job["job_kind"] != "import":
    return _conflict("A reviewed repair run is stopped through its own review action.")
  # Which file and year, for the approver of a staged undo.
  preview |= {key: job[key] for key in ("filename", "fiscal_year_start", "fiscal_year_end")}
  if state in ("undone", "failed"):
    return OperationOutcome(ok=True, dry_run=True, preview={**preview, "would_change": False})

  others = await attempt(
    session,
    """SELECT 1 FROM sie_imports WHERE company_id = :c AND id <> :i AND job_state NOT IN ('completed', 'undone', 'failed')
         AND NOT (:undoing AND supersedes_import_id IS NOT DISTINCT FROM :i) LIMIT 1""",
    {"c": company_id, "i": job["id"], "undoing": job["job_phase"] == "undo"},
  )
  if others.error is not None:
    return _failed(others.error)
  if others.rows:
    return _conflict("Another SIE execution must finish before undo.")
  locked = await _undo_lock(session, company_id, job)
  if locked is not None:
    return locked
  held = await attempt(
    session,
    "SELECT 1 FROM fiscal_periods WHERE company_id = :c AND id = :p AND import_hold IS NOT NULL AND import_hold <> :i",
    {"c": company_id, "p": job["fiscal_period_id"], "i": job["id"]},
  )
  if held.error is not None:
    return _failed(held.error)
  if held.rows:
    return _conflict("The period has another execution.")
  posted = await attempt(
    session,
    "SELECT count(*) AS entries FROM journal_entries WHERE company_id = :c AND import_batch_id = :i AND status = 'posted'",
    {"c": company_id, "i": job["id"]},
  )
  if posted.error is not None:
    return _failed(posted.error)
  return OperationOutcome(
    ok=True,
    dry_run=True,
    preview={
      **preview,
      "would_change": True,
      "method": "batch_storno",
      "posted_entries_to_reverse": posted.rows[0]["entries"],
      "posted_entries_deleted": 0,
      "note": ("Every posted entry of the import gets a reversing entry; nothing is deleted. The RPC re-checks locks and live corrections at commit."),
    },
  )
