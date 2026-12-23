"""Two-step fetch for journal_entry_lines scoped by journal_entries filters (port of lib/bookkeeping/entry-lines.ts,
bookkeeping.api.05).

Accounted wrote this to stop PostgREST compiling a `journal_entries!inner(...)` embed into a correlated LATERAL join
that walked every tenant's lines (13.6 s against an 8 s statement_timeout). The fix drives the query from the
journal_entries side, and its contract is kept here so ported call sites read the same:

  1. fetch the matching journal_entries (id + whatever entry columns the caller needs), paged on id;
  2. fetch journal_entry_lines with `journal_entry_id IN (chunk)` in chunks of ENTRY_ID_CHUNK_SIZE ids, paged on id;
  3. reattach the parent entry to each line under the key the embed produced (`journal_entries` by default), and sort
     all lines by id ascending (the old `.order('id')`).

The PostgREST filter callbacks become `EntryLinesQuery`, a small builder with the filter methods the call sites use
(`eq`, `in_`, `gte`, ...): `filter_entries=lambda q: q.eq("company_id", c).in_("status", ["posted"])`. It MUST filter on
company_id: that is the tenant scope. Rows come back as PostgREST's JSON carried them (api.bookkeeping.rows.pg_row).
"""

import functools
import json
import re
from collections.abc import Callable, Sequence
from datetime import date
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.fetch_all import fetch_all_rows
from api.bookkeeping.rows import pg_row
from api.common.gl_lines import get_entries_with_account_lines
from api.common.utils import chunk

# Max journal_entry ids per `IN` filter (the request-URL bound in Accounted).
ENTRY_ID_CHUNK_SIZE = 100

# How many line chunks Accounted fetched in parallel; one session runs them one after the other.
CHUNK_BATCH_SIZE = 5

_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]*$")


def _column(name: str) -> str:
  if not _IDENTIFIER.match(name):
    raise ValueError(f"not a column name: {name!r}")
  return name


class EntryLinesQuery:
  """The filter half of a PostgREST query builder over one table: each method adds an AND-ed condition and returns
  the builder. `where(sql, **params)` takes a raw condition for what the methods do not cover."""

  def __init__(self, table: str) -> None:
    self.table = table
    self.clauses: list[str] = []
    self.params: dict[str, Any] = {}

  def _param(self, value: Any) -> str:
    name = f"p{len(self.params)}"
    self.params[name] = value
    return f":{name}"

  def _compare(self, column: str, op: str, value: Any) -> "EntryLinesQuery":
    # PostgREST sent every filter value as text and Postgres cast it to the column's type.
    return self.where(f"{_column(column)} {op} CAST(CAST({self._param(_text(value))} AS text) AS {_pg_type(self.table, column)})")

  def eq(self, column: str, value: Any) -> "EntryLinesQuery":
    return self._compare(column, "=", value)

  def neq(self, column: str, value: Any) -> "EntryLinesQuery":
    return self._compare(column, "<>", value)

  def gt(self, column: str, value: Any) -> "EntryLinesQuery":
    return self._compare(column, ">", value)

  def gte(self, column: str, value: Any) -> "EntryLinesQuery":
    return self._compare(column, ">=", value)

  def lt(self, column: str, value: Any) -> "EntryLinesQuery":
    return self._compare(column, "<", value)

  def lte(self, column: str, value: Any) -> "EntryLinesQuery":
    return self._compare(column, "<=", value)

  def in_(self, column: str, values: list[Any]) -> "EntryLinesQuery":
    return self.where(f"{_column(column)} = ANY(CAST(CAST({self._param([_text(v) for v in values])} AS text[]) AS {_pg_type(self.table, column)}[]))")

  def is_(self, column: str, value: bool | None) -> "EntryLinesQuery":
    keyword = {None: "NULL", True: "TRUE", False: "FALSE"}[value]
    return self.where(f"{_column(column)} IS {keyword}")

  def contains(self, column: str, value: Any) -> "EntryLinesQuery":
    """`.contains(col, {...})`: jsonb containment (@>)."""
    return self.where(f"{_column(column)} @> CAST({self._param(json.dumps(value))} AS jsonb)")

  def where(self, sql: str, **params: Any) -> "EntryLinesQuery":
    self.clauses.append(f"({sql})")
    self.params.update(params)
    return self

  def condition(self) -> str:
    return " AND ".join(self.clauses) if self.clauses else "TRUE"


def _text(value: Any) -> str | None:
  if value is None:
    return None
  if isinstance(value, bool):
    return "true" if value else "false"
  return str(value)


def _pg_type(table: str, column: str) -> str:
  """The column's type for the filter value's cast (PostgREST cast the text value to it)."""
  return _COLUMN_TYPES.get(table, {}).get(column, "text")


_COLUMN_TYPES: dict[str, dict[str, str]] = {
  "journal_entries": {
    "id": "uuid",
    "company_id": "uuid",
    "user_id": "uuid",
    "fiscal_period_id": "uuid",
    "source_id": "uuid",
    "reverses_id": "uuid",
    "reversed_by_id": "uuid",
    "correction_of_id": "uuid",
    "entry_date": "date",
    "voucher_number": "integer",
    "created_at": "timestamptz",
    "updated_at": "timestamptz",
    "committed_at": "timestamptz",
    "committed_by": "uuid",
    "import_batch_id": "uuid",
    "source_proposal_id": "uuid",
    "source_ordinal": "integer",
    "source_voucher_number": "integer",
    "bank_booking_context": "jsonb",
  },
  "journal_entry_lines": {
    "id": "uuid",
    "journal_entry_id": "uuid",
    "account_id": "uuid",
    "debit_amount": "numeric",
    "credit_amount": "numeric",
    "amount_in_currency": "numeric",
    "exchange_rate": "numeric",
    "sort_order": "integer",
    "created_at": "timestamptz",
  },
}

type QueryFilter = Callable[[EntryLinesQuery], EntryLinesQuery]


def ensure_columns(select: str, required: list[str]) -> str:
  """Ensure `required` columns are present in a comma-separated select list (`*` covers them)."""
  parts = [s.strip() for s in select.split(",") if s.strip()]
  if "*" in parts:
    return ", ".join(parts)
  for column in required:
    if column not in parts:
      parts.append(column)
  return ", ".join(parts)


def _select_list(select: str) -> str:
  return ", ".join(part if part == "*" else _column(part) for part in (s.strip() for s in select.split(",")) if part)


def compare_by_id(a: dict[str, Any], b: dict[str, Any]) -> int:
  """compareById: sort by id ascending; rows without an id keep their relative order."""
  a_id = a.get("id")
  b_id = b.get("id")
  if not isinstance(a_id, str) or not isinstance(b_id, str):
    return 0
  return -1 if a_id < b_id else 1 if a_id > b_id else 0


async def _page(session: AsyncSession, sql: str, params: dict[str, Any], from_: int, to: int) -> dict[str, Any]:
  """One `.range(from, to)` page as the PostgREST result shape: {data} or {error}."""
  try:
    async with session.begin_nested():
      rows = (await session.execute(text(f"{sql} ORDER BY id ASC LIMIT {to - from_ + 1} OFFSET {from_}"), params)).mappings().all()
  except DBAPIError as e:
    return {"data": None, "error": e}
  return {"data": [pg_row(row) for row in rows], "error": None}


async def _fetch_line_chunk(session: AsyncSession, chunk: list[str], select: str, filter_lines: QueryFilter | None) -> list[dict[str, Any]]:
  """journal_entry_lines for one chunk of entry ids, paged on the line PK."""
  query = EntryLinesQuery("journal_entry_lines").where("journal_entry_id = ANY(CAST(:entry_ids AS text[])::uuid[])", entry_ids=chunk)
  if filter_lines is not None:
    query = filter_lines(query)
  sql = f"SELECT {_select_list(select)} FROM journal_entry_lines WHERE {query.condition()}"
  return await fetch_all_rows(lambda from_, to: _page(session, sql, query.params, from_, to), dedupe_by=lambda r: str(r.get("id")))


async def fetch_lines_by_entry_ids(
  session: AsyncSession, entry_ids: list[str], line_columns: str, filter_lines: QueryFilter | None = None
) -> list[dict[str, Any]]:
  """fetchLinesByEntryIds: journal_entry_lines for an explicit list of journal_entry ids, in chunks of
  ENTRY_ID_CHUNK_SIZE, each paged; returned sorted by id ascending. For callers that already hold the parent entries
  (SIE export); most want fetch_entry_lines."""
  if not entry_ids:
    return []
  select = ensure_columns(line_columns, ["id", "journal_entry_id"])
  chunks = chunk(entry_ids, ENTRY_ID_CHUNK_SIZE)
  all_lines: list[dict[str, Any]] = []
  for ids in chunks:
    all_lines.extend(await _fetch_line_chunk(session, ids, select, filter_lines))
  # Chunk concatenation is not globally ordered: re-sort so callers see the old single query's id order.
  all_lines.sort(key=functools.cmp_to_key(compare_by_id))
  return all_lines


_ATTACH_DEFAULT = "journal_entries"
_UNSET: Any = object()


async def fetch_entry_lines(
  session: AsyncSession,
  *,
  line_columns: str,
  filter_entries: QueryFilter,
  entry_columns: str | None = None,
  filter_lines: QueryFilter | None = None,
  attach_entries_as: str | None = _UNSET,
) -> list[dict[str, Any]]:
  """fetchEntryLines: journal_entry_lines whose parent journal_entries match `filter_entries`, with the parent entry
  reattached to each line under `attach_entries_as` ('journal_entries' by default; None skips it). `id` is always
  selected on the entry side, `id` and `journal_entry_id` on the line side."""
  entry_select = ensure_columns(entry_columns if entry_columns is not None else "id", ["id"])
  attach_key = _ATTACH_DEFAULT if attach_entries_as is _UNSET else attach_entries_as

  query = filter_entries(EntryLinesQuery("journal_entries"))
  sql = f"SELECT {_select_list(entry_select)} FROM journal_entries WHERE {query.condition()}"
  entries = await fetch_all_rows(lambda from_, to: _page(session, sql, query.params, from_, to), dedupe_by=lambda e: e["id"])
  if not entries:
    return []

  entry_by_id = {entry["id"]: entry for entry in entries}
  lines = await fetch_lines_by_entry_ids(session, [entry["id"] for entry in entries], line_columns, filter_lines)
  if attach_key:
    for line in lines:
      line[attach_key] = entry_by_id.get(line.get("journal_entry_id"))  # type: ignore[arg-type]
  return lines


class AccountLinesEntryLine(TypedDict):
  id: str
  account_number: str
  debit_amount: Any
  credit_amount: Any


class AccountLinesEntry(TypedDict):
  """A verifikat as fetch_entries_with_account_lines returns it; `lines` ordered by account_number, sort_order and id."""

  id: str
  voucher_series: str | None
  voucher_number: int
  entry_date: str
  description: str
  status: str
  source_type: str | None
  source_id: str | None
  reverses_id: str | None
  correction_of_id: str | None
  lines: list[AccountLinesEntryLine]


async def fetch_entries_with_account_lines(
  session: AsyncSession,
  company_id: UUID,
  *,
  start: date,
  end: date,
  accounts: Sequence[str],
  statuses: Sequence[Literal["posted", "reversed"]],
  all_lines: bool,
) -> list[AccountLinesEntry]:
  """fetchEntriesWithAccountLines: the verifikat of a company dated in [start, end] with one of `statuses` that have a
  line on `accounts`, ordered by id, each with its lines on `accounts` (or, with `all_lines`, every line it has): one
  get_entries_with_account_lines call instead of paging the period's entries and then their lines. For the verifikat
  behind a few accounts (EU sales, fiktiv moms).

  The TS answered null when the database lacked the RPC (PGRST202/42883/42501) so its caller fell back to the paged
  read; the function is Python here (api.common.gl_lines) and always exists, so this always answers the rows. Any
  database error propagates."""
  rows = await get_entries_with_account_lines(session, company_id, start, end, list(accounts), list(statuses), all_lines)
  return rows  # type: ignore[return-value]
