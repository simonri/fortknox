"""The retag history of posted lines (port of src/lib/dimensions/retag-log.ts).

dimension_retag_log holds one immutable row per changed line, written by retag_line_dimensions
(api.dimensions.retag_service) before it touches the line, with the old and the new bag, who, when and why. The log
has no foreign keys to its lines, so it outlives an undone import: a filter that matches no live entry still answers
the history it holds.
"""

from typing import Any, NotRequired, TypedDict

from api.accounts.ops import LedgerOperationContext, OperationOutcome, attempt, failure


class RetagLogFilter(TypedDict):
  journal_entry_id: NotRequired[str | None]
  line_id: NotRequired[str | None]
  limit: int
  offset: int


class RetagLogEntry(TypedDict):
  retag_log_id: str
  journal_entry_id: str
  line_id: str
  old_dimensions: dict[str, str]
  new_dimensions: dict[str, str]
  actor: str | None
  reason: str
  created_at: Any


class RetagLogPage(TypedDict):
  entries: list[RetagLogEntry]
  count: int
  total_count: int
  has_more: bool
  next_offset: NotRequired[int]


async def list_dimension_retag_log(ctx: LedgerOperationContext, filter: RetagLogFilter) -> OperationOutcome:  # noqa: A002 (the TS's name)
  """A page of the company's retag history, newest first (created_at, then id, both descending). Success data:
  RetagLogPage. A read error answers UNKNOWN_ERROR with the driver's error."""
  where = ["company_id = :c"]
  params: dict[str, Any] = {"c": ctx.company_id}
  if filter.get("journal_entry_id"):
    where.append("journal_entry_id = :entry")
    params["entry"] = filter["journal_entry_id"]
  if filter.get("line_id"):
    where.append("line_id = :line")
    params["line"] = filter["line_id"]
  offset, limit = filter["offset"], filter["limit"]
  clause = " AND ".join(where)

  # select(..., { count: 'exact' }) with .range(): the page and the exact total of the filter, one consistent read.
  result = await attempt(
    ctx.session,
    f"""
      SELECT id, journal_entry_id, line_id, old_dimensions, new_dimensions, actor, reason, created_at,
             count(*) OVER () AS total_count
      FROM dimension_retag_log
      WHERE {clause}
      ORDER BY created_at DESC, id DESC
      LIMIT :limit OFFSET :offset
    """,
    {**params, "limit": max(limit, 0), "offset": offset},
  )
  error = result.error
  if error is None and not result.rows and offset > 0:
    # A window past the end carries no total; PostgREST counted the filter and refused an offset beyond it (416,
    # PGRST103), which reached the service as an error.
    counted = await attempt(ctx.session, f"SELECT count(*) AS n FROM dimension_retag_log WHERE {clause}", params)
    error = counted.error
    total_rows = counted.first["n"] if counted.first else 0
    if error is None and offset > total_rows:
      error = _RangeNotSatisfiable(offset, total_rows)
  if error is not None:
    ctx.log.error("dimension retag log read failed", error=str(error))
    return failure("UNKNOWN_ERROR", error=error)

  entries: list[RetagLogEntry] = []
  total: int | None = None
  for row in result.rows:
    total = row.pop("total_count")
    row_id = row.pop("id")
    entries.append({"retag_log_id": row_id, **row})  # type: ignore[typeddict-item]
  if total is None:
    total = offset + len(entries)
  has_more = offset + len(entries) < total
  page: RetagLogPage = {"entries": entries, "count": len(entries), "total_count": total, "has_more": has_more}
  if has_more:
    page["next_offset"] = offset + len(entries)
  return OperationOutcome(ok=True, data=page)


class _RangeNotSatisfiable(Exception):
  """PostgREST's PGRST103: the requested range starts past the counted total."""

  code = "PGRST103"

  def __init__(self, offset: int, total: int) -> None:
    super().__init__(f"Requested range not satisfiable: An offset of {offset} was requested, but there are only {total} rows.")
