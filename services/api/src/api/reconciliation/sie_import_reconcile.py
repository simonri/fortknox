"""Port of the `reconcile_sie_import(p_company_id, p_import_id, p_actor)` RPC (db_objects: reconciliation by name,
python_service; SECURITY DEFINER), from its only body, 20260911140515_sie_import_job_backbone.

It is SIE import-job machinery, not account reconciliation: after a worker step whose HTTP response was lost, it
re-reads the job under the company's SIE lock and puts it back on the queue in the state its committed progress
implies. The manifest maps it to reconciliation by its name; import_export's SIE job worker calls it from here
(DECISIONS, reconciliation gate; FOLLOWUPS).

In order, as the SQL did:
1. authorize_sie_execution(company, actor) (42501 'SIE import requires company write access').
2. The company's SIE advisory lock (`pg_advisory_xact_lock(hashtextextended('sie-company:' || company, 0))`), held to
   the end of the transaction.
3. The job row FOR UPDATE; no row, or a row with no job_state, raises 'SIE execution not found' (P0002).
4. A terminal job (completed, undone, failed) is returned unchanged; so is a queued replacement whose fiscal period is
   still held by the import it supersedes.
5. Otherwise job_attempt + 1, the worker lease cleared, job_state from job_phase (prepare -> preparing, undo ->
   undoing, finalize -> finalizing, vouchers -> finalizing when every chunk is done else running), and a vouchers
   job with every chunk done moves to the finalize phase. The updated row is returned.

Accounted's PostgREST pre-request hook gave the RPC a 30 s statement_timeout; apply_rpc_statement_timeout sets it for
the rest of the caller's transaction, as the hook did for the request.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.sie_execution import authorize_sie_execution
from api.common.db.statement_timeout import apply_rpc_statement_timeout

SIE_EXECUTION_NOT_FOUND = "SIE execution not found"
_TERMINAL_STATES = ("completed", "undone", "failed")


class SieExecutionNotFound(Exception):
  """The RPC's `RAISE EXCEPTION 'SIE execution not found' USING ERRCODE = 'P0002'`."""

  sqlstate = "P0002"

  def __init__(self) -> None:
    super().__init__(SIE_EXECUTION_NOT_FOUND)


async def reconcile_sie_import(session: AsyncSession, company_id: UUID, import_id: UUID, actor: UUID | None) -> dict[str, Any]:
  """Return the sie_imports row after re-queueing it from its committed progress (see the module docstring)."""
  await apply_rpc_statement_timeout(session, "reconcile_sie_import")
  await authorize_sie_execution(session, company_id, actor)
  await session.execute(
    text("SELECT pg_advisory_xact_lock(hashtextextended('sie-company:' || CAST(:c AS uuid)::text, 0))"),
    {"c": str(company_id)},
  )
  found = (
    await session.execute(
      text("SELECT * FROM sie_imports WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE"),
      {"id": str(import_id), "c": str(company_id)},
    )
  ).first()
  if found is None or found._mapping["job_state"] is None:
    raise SieExecutionNotFound()
  job = dict(found._mapping)
  if job["job_state"] in _TERMINAL_STATES:
    return job
  if job["job_state"] == "queued" and job["supersedes_import_id"] is not None:
    held = (
      await session.execute(
        text("SELECT 1 FROM fiscal_periods WHERE id = CAST(:fp AS uuid) AND import_hold = CAST(:sup AS uuid)"),
        {"fp": None if job["fiscal_period_id"] is None else str(job["fiscal_period_id"]), "sup": str(job["supersedes_import_id"])},
      )
    ).first()
    if held is not None:
      return job
  # Receipt and progress are in the voucher transaction, so this observes the committed step, even if its HTTP
  # response never reached the worker.
  updated = (
    await session.execute(
      text("""
        UPDATE sie_imports SET job_attempt = job_attempt + 1, worker_id = NULL,
          lease_until = NULL, next_attempt_at = NULL,
          job_state = CASE job_phase WHEN 'prepare' THEN 'preparing' WHEN 'undo' THEN 'undoing'
            WHEN 'finalize' THEN 'finalizing' ELSE CASE WHEN chunks_done = chunks_total
              THEN 'finalizing' ELSE 'running' END END,
          job_phase = CASE WHEN job_phase = 'vouchers' AND chunks_done = chunks_total THEN 'finalize' ELSE job_phase END
         WHERE id = CAST(:id AS uuid) RETURNING *
      """),
      {"id": str(import_id)},
    )
  ).one()
  return dict(updated._mapping)
