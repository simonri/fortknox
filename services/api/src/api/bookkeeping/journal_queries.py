"""Journal-entry reads the verifikat routes share (bookkeeping.api.02): the PostgREST selects
`*, lines:journal_entry_lines(*)` by id, as rows in api.bookkeeping.rows' JSON shape.

A malformed id is what PostgREST answered for it: an error (Postgres' 22P02 on the uuid cast), which the callers read
as "not found" where the TS did.
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row

type Entry = dict[str, Any]


async def lines_by_entry(session: AsyncSession, entry_ids: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
  """The embedded `lines:journal_entry_lines(*)` of each entry, by entry id, in line order."""
  if not entry_ids:
    return {}
  rows = (
    (
      await session.execute(
        text("SELECT * FROM journal_entry_lines WHERE journal_entry_id = ANY(CAST(:ids AS uuid[])) ORDER BY sort_order, created_at, id"),
        {"ids": list(entry_ids)},
      )
    )
    .mappings()
    .all()
  )
  out: dict[str, list[dict[str, Any]]] = {entry_id: [] for entry_id in entry_ids}
  for row in rows:
    line = pg_row(row)
    out.setdefault(line["journal_entry_id"], []).append(line)
  return out


async def with_lines(session: AsyncSession, headers: Sequence[Any]) -> list[Entry]:
  """Header rows with their `lines` embedded, in the headers' order."""
  entries = [pg_row(h) for h in headers]
  lines = await lines_by_entry(session, [e["id"] for e in entries])
  return [{**e, "lines": lines.get(e["id"], [])} for e in entries]


async def entry_with_lines(session: AsyncSession, company_id: UUID | str, entry_id: str) -> Entry | None:
  """`.from('journal_entries').select('*, lines:journal_entry_lines(*)').eq('id', id).eq('company_id', c).single()`:
  the entry, or None for PostgREST's error (no row, or an id Postgres cannot read as a uuid)."""
  try:
    async with session.begin_nested():
      header = (
        (
          await session.execute(
            text("SELECT * FROM journal_entries WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"),
            {"id": entry_id, "c": str(company_id)},
          )
        )
        .mappings()
        .one_or_none()
      )
      if header is None:
        return None
      return (await with_lines(session, [header]))[0]
  except DBAPIError:
    return None


async def entries_with_lines(session: AsyncSession, company_id: UUID | str, entry_ids: Sequence[str], *, order: str = "") -> list[Entry]:
  """`.select('*, lines:journal_entry_lines(*)').eq('company_id', c).in('id', ids)` (with an optional ORDER BY)."""
  if not entry_ids:
    return []
  headers = (
    (
      await session.execute(
        text(f"SELECT * FROM journal_entries WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[])){' ORDER BY ' + order if order else ''}"),
        {"c": str(company_id), "ids": list(entry_ids)},
      )
    )
    .mappings()
    .all()
  )
  return await with_lines(session, headers)
