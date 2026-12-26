"""What the company already has for an SIE file: earlier imports and remembered account mappings (checkDuplicateImport,
findOverlappingPeriodImports, checkDuplicatePeriodImport and loadMappings of src/lib/import/sie-import.ts, and
calculateFileHash of sie-parser.ts; the rest of those files is import_export.api.10's and .11's)."""

import hashlib
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL
from api.parties.rows import json_rows


def calculate_file_hash(content: str) -> str:
  return hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()


async def check_duplicate_import(session: AsyncSession, company_id: UUID | str, content: str) -> dict[str, Any] | None:
  """The import in place that was made from this very file. A failed read, or several of them, reads as none."""
  found = await attempt(
    session,
    f"SELECT * FROM sie_imports WHERE company_id = :c AND file_hash = :h AND {SIE_IMPORT_IN_PLACE_SQL} LIMIT 2",
    {"c": company_id, "h": calculate_file_hash(content)},
  )
  return json_rows(found)[0] if len(found.rows) == 1 else None


async def find_overlapping_period_imports(session: AsyncSession, company_id: UUID | str, start: str, end: str) -> list[dict[str, Any]]:
  """Every import in place whose year overlaps the range, newest first. Several can (issue #1667), and one that resolves
  earlier imports must handle them all; a failed read raises, or a replacement would import on top of rows it never saw."""
  found = await attempt(
    session,
    f"SELECT * FROM sie_imports WHERE company_id = :c AND {SIE_IMPORT_IN_PLACE_SQL} "
    + "AND fiscal_year_start <= CAST(CAST(:e AS text) AS date) AND fiscal_year_end >= CAST(CAST(:s AS text) AS date) "
    + "ORDER BY imported_at DESC NULLS LAST, created_at DESC, id DESC",
    {"c": company_id, "s": start, "e": end},
  )
  if found.error is not None:
    raise found.error
  return json_rows(found)


async def check_duplicate_period_import(session: AsyncSession, company_id: UUID | str, start: str, end: str) -> dict[str, Any] | None:
  """The year's own import, since two files of one year would book its verifikat twice (BFL 4:1). An append to it
  (issue #108) is undone on its own, so it only answers when there is no base."""
  overlapping = await find_overlapping_period_imports(session, company_id, start, end)
  return next((row for row in overlapping if not row["base_import_id"]), overlapping[0] if overlapping else None)


async def load_mappings(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """The company's remembered account mappings, all of them, by source account."""
  found = await attempt(session, "SELECT * FROM sie_account_mappings WHERE company_id = :c ORDER BY source_account", {"c": company_id})
  if found.error is not None:
    raise found.error
  return json_rows(found)
