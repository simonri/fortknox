"""Reading a company's stored profile, in a module of its own so the light readers (the package start gate in every
route) need nothing else from the capabilities resolver (port of src/lib/modules/stored-profile.ts, ported early by
tenancy.api.06)."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.companies.profiles import StoredProfile


async def read_stored_profile(session: AsyncSession, company_id: UUID | str) -> StoredProfile | None:
  """A company's stored profile (companies.profile_id and profile_version), in a read of its own beside the company row.
  None when none is stored and when the read fails: a failed read, or a deploy that reaches a database without the
  columns yet, then resolves to Standard (every package on) instead of failing the menu or the report. A reader never
  hides on a guess. The savepoint keeps a failed read from aborting the caller's transaction."""
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text("SELECT profile_id, profile_version FROM companies WHERE id = CAST(:c AS uuid)"),
          {"c": str(company_id)},
        )
      ).first()
  except Exception:
    return None
  if row is None or not row.profile_id:
    return None
  return StoredProfile(id=row.profile_id, version=row.profile_version)
