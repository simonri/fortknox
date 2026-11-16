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

  await session.execute(
    text("""
      INSERT INTO public.dimensions (company_id, sie_dim_no, name, resets_annually, is_system, sort_order)
      VALUES
        (:c, 1, 'Kostnadsställe', true,  true, 10),
        (:c, 6, 'Projekt',        false, true, 20)
      ON CONFLICT (company_id, sie_dim_no) DO NOTHING
    """),
    {"c": company_id},
  )
