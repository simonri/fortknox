"""End of the company's SIE-migration data coverage (port of src/lib/bookkeeping/migration-coverage-end.ts)."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL


async def fetch_migration_coverage_end(session: AsyncSession, company_id: UUID | str) -> str | None:
  """fetchMigrationCoverageEnd: the latest entry_date among posted imported verifikat, or None without a completed import.

  Derived from journal_entries, not sie_imports.fiscal_year_end: a mid-year file still declares the whole fiscal year.
  Armed only by a completed import, since API clients can mark their own entries as imports. The importer's
  omföringsverifikation is excluded: its fiscal-year-end date says nothing about how far the source ledger reached. A
  failed read is None, "no migration"."""
  params = {"c": str(company_id)}
  try:
    async with session.begin_nested():
      in_place = await session.execute(text(f"SELECT 1 FROM sie_imports WHERE company_id = CAST(:c AS uuid) AND {SIE_IMPORT_IN_PLACE_SQL} LIMIT 1"), params)
      if in_place.first() is None:
        return None
      latest = await session.scalar(
        text("""
          SELECT entry_date FROM journal_entries
           WHERE company_id = CAST(:c AS uuid) AND status = 'posted' AND source_type = 'import' AND description NOT LIKE 'Omföringsverifikation:%'
           ORDER BY entry_date DESC LIMIT 1
        """),
        params,
      )
  except DBAPIError:
    return None
  return None if latest is None else latest.isoformat()
