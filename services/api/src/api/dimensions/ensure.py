"""ensure_company_dimensions (db_objects: ledger, python_service): seed the system dimensions 1 (Kostnadsställe) and
6 (Projekt) for a company, idempotently. Lazy seeding keeps core zero-config for companies that never touch
dimensions."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class EnsureDimensionsError(Exception):
  """The function's RAISE EXCEPTION (SQLSTATE P0001): the acting user is not a member of the company."""

  def __init__(self, message: str) -> None:
    super().__init__(message)
    self.message = message
    self.sqlstate = "P0001"


async def ensure_company_dimensions(session: AsyncSession, company_id: UUID) -> None:
  # Tenant guard: an acting user must be a member of the company. A request without one (a cron, a worker) is
  # trusted: server code scopes by company_id. auth.uid() is app.current_user_id() (PLAN 4.1 step 3).
  refused = (
    await session.execute(
      text("SELECT app.current_user_id() IS NOT NULL AND NOT public.caller_is_company_member(:c)"),
      {"c": company_id},
    )
  ).scalar_one()
  if refused:
    raise EnsureDimensionsError(f"not a member of company {company_id}")

  # Both present: nothing to seed and nothing proposed. ON CONFLICT DO NOTHING alone is not enough, since BEFORE
  # INSERT row triggers (the writer-role gate) run before the conflict check.
  present = (
    await session.execute(
      text("SELECT count(*) FROM public.dimensions WHERE company_id = :c AND sie_dim_no IN (1, 6)"),
      {"c": company_id},
    )
  ).scalar_one()
  if present == 2:
    return

  # A read-only member cannot seed: same predicate as enforce_company_writer_role. The caller reads what exists.
  read_only = (
    await session.execute(
      text("SELECT public.jwt_caller_is_end_user() AND NOT public.caller_can_write_company(:c)"),
      {"c": company_id},
    )
  ).scalar_one()
  if read_only:
    return

  await session.execute(
    text("""
      INSERT INTO public.dimensions (company_id, sie_dim_no, name, resets_annually, is_system, sort_order)
      SELECT CAST(:c AS uuid), v.sie_dim_no, v.name, v.resets_annually, true, v.sort_order
      FROM (VALUES
        (1, 'Kostnadsställe', true,  10),
        (6, 'Projekt',        false, 20)
      ) AS v(sie_dim_no, name, resets_annually, sort_order)
      WHERE NOT EXISTS (
        SELECT 1 FROM public.dimensions d
        WHERE d.company_id = :c AND d.sie_dim_no = v.sie_dim_no
      )
      ON CONFLICT (company_id, sie_dim_no) DO NOTHING
    """),
    {"c": company_id},
  )
