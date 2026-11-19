"""End of the company's SIE-migration data coverage (port of src/lib/transactions/migration-coverage.ts).

The latest entry_date among posted imported verifikat drives the quiet "från perioden före din migrering" marker on
inbox rows.

Derived from journal_entries, NOT from sie_imports.fiscal_year_end: a SIE file exported mid-year still declares the
full fiscal year in #RAR 0, so for a mid-year migrator fiscal_year_end is a FUTURE date and every new bank transaction
satisfied `date <= cutoff` until New Year (the 2026-08-30 user report). The imported vouchers themselves end where the
old system's data ends, which is the boundary the marker is about.

Armed only when a completed sie_imports row exists: source_type='import' is accepted from API clients too
(CreateJournalEntrySchema), so without the gate a third-party backfill labeled 'import' would paint a false
pre-migration marker across a company that never migrated.

The importer's omföringsverifikation (skipped-voucher adjustment) is excluded by its hardcoded description prefix: it
is deliberately dated at fiscal year end (sie-import.ts) and would reintroduce the future-date bug for any import with
skipped vouchers. Excluding by description rather than by its 'M' voucher series keeps genuine series-M vouchers from
the source file in the max. Accepted residuals (the TS's): bank movement covered only by the omföring falls outside the
cutoff, and an inline rättelse renaming the omföring re-admits its fiscal-year-end date for that one company.

Undo/replace of an import deletes or recreates these entries, so the cutoff self-corrects with no stored state.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

# The importer's description prefix (PostgREST `.not('description', 'like', ...)`: NOT (description LIKE ...), which
# also leaves out a NULL description, as the TS query did).
OMFORING_DESCRIPTION_LIKE = "Omföringsverifikation:%"


async def fetch_migration_coverage_end(session: AsyncSession, company_id: UUID | str) -> str | None:
  """fetchMigrationCoverageEnd: the latest entry_date (YYYY-MM-DD) of the company's posted imported verifikat, None
  when the company has no completed migration or no such entry (callers render no marker). A failed read answers
  None, as the TS ignored the query's error."""
  params = {"c": str(company_id), "omforing": OMFORING_DESCRIPTION_LIKE}
  try:
    async with session.begin_nested():
      completed = (
        await session.execute(text("SELECT id FROM sie_imports WHERE company_id = CAST(:c AS uuid) AND status = 'completed' LIMIT 1"), params)
      ).first()
  except DBAPIError:
    return None
  if completed is None:
    return None

  try:
    async with session.begin_nested():
      entry_date = (
        await session.execute(
          text("""
            SELECT entry_date FROM journal_entries
             WHERE company_id = CAST(:c AS uuid) AND status = 'posted' AND source_type = 'import' AND NOT (description LIKE :omforing)
             ORDER BY entry_date DESC LIMIT 1
          """),
          params,
        )
      ).scalar()
  except DBAPIError:
    return None
  return entry_date.isoformat() if entry_date is not None else None
