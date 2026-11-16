"""The SIE import job's write-access check: the port of `authorize_sie_execution` (db_objects: auth, python_service;
migration 20260911140515_sie_import_job_backbone), the helper every SIE job RPC (lock_sie_execution,
reconcile_sie_import, replace_sie_import_job, acknowledge_sie_opening_balance_review, ...) runs before touching the
job. import_export's ports of those RPCs call it in their own transaction.

Accounted let the service role through and otherwise required auth.uid() to be the job's actor. Fortknox has no
database roles (PLAN 4.1 step 4): `auth.uid()` is `app.user_id` (app.current_user_id()), and a context without a user
is the API's own worker, the service role's case. Either way the actor must be a non-viewer member of the company.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SIE_WRITE_ACCESS_REQUIRED = "SIE import requires company write access"


class SieExecutionDenied(Exception):
  """The RPC's `RAISE EXCEPTION 'SIE import requires company write access' USING ERRCODE = '42501'`."""

  sqlstate = "42501"

  def __init__(self) -> None:
    super().__init__(SIE_WRITE_ACCESS_REQUIRED)


async def authorize_sie_execution(session: AsyncSession, company_id: UUID | None, actor: UUID | None) -> None:
  """Raise SieExecutionDenied unless `actor` may run an SIE import in `company_id`."""
  if actor is None or company_id is None:
    raise SieExecutionDenied()
  row = (
    await session.execute(
      text("""
        SELECT app.current_user_id() AS caller,
               EXISTS (SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :a AND role <> 'viewer') AS writer
      """),
      {"c": company_id, "a": actor},
    )
  ).one()
  if (row.caller is not None and str(row.caller) != str(actor)) or not row.writer:
    raise SieExecutionDenied()
