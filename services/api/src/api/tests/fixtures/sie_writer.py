"""Batch and ordinal identity for SIE writer regression tests: the port of Accounted's tests/pg/sie-writer-fixture.ts.

Accounted's writer regression cases called `public.write_sie_job_entries(company, user, period, entries_json)`, the
private chunk writer, which only takes entries that name their import batch (sieImportId) and their place in it
(sourceOrdinal). The fixture wrapped the pool's query(): for that one call it opened a transaction, made a completed
sie_imports batch when no entry named one, gave every entry the batch and its index, and committed. It supplied
identity without bypassing any ledger guard.

write_sie_job_entries is a python_service (import_export ports it with import_sie_chunk), so here the fixture is the
preparation alone: `sie_writer_entries` returns the entries the writer is handed. The test's `session` already runs in
one transaction (rolled back), so there is no BEGIN/COMMIT of its own. Entry keys stay the writer's JSON keys.
"""

from typing import Any
from uuid import UUID

from api.tests.fixtures.pg import scalar
from sqlalchemy.ext.asyncio import AsyncSession


async def sie_writer_entries(session: AsyncSession, company_id: UUID, user_id: UUID, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """The entries with sieImportId (the first entry's that names one, else a new completed batch) and sourceOrdinal."""
  # entries.find(entry => entry.sieImportId)?.sieImportId: the first truthy one.
  batch = next((entry["sieImportId"] for entry in entries if entry.get("sieImportId")), None)
  if not batch:
    batch = await scalar(
      session,
      """
      INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status)
      VALUES (:c, :u, 'writer-regression.se', md5(gen_random_uuid()::text), 4, 'completed') RETURNING id
      """,
      c=company_id,
      u=user_id,
    )
  # {...entry, sieImportId: entry.sieImportId ?? batch, sourceOrdinal: index}: `??` keeps any value but null/undefined.
  return [
    {**entry, "sieImportId": entry["sieImportId"] if entry.get("sieImportId") is not None else batch, "sourceOrdinal": index}
    for index, entry in enumerate(entries)
  ]
