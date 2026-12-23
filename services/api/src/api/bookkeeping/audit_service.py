"""Audit service: read-only access to the audit log (port of src/lib/core/audit/audit-service.ts, bookkeeping.api.09).

The audit log is written exclusively by database triggers (write_audit_log); this module only reads it, for
compliance reporting and investigation. Rows are answered as PostgREST carried them (`select('*')`, pg_row).
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_error_message, pg_row
from api.public_v1 import service as public_v1


@dataclass(frozen=True, slots=True)
class AuditLogFilters:
  action: str | None = None
  table_name: str | None = None
  record_id: str | None = None
  from_date: str | None = None
  to_date: str | None = None
  page: int | None = None
  page_size: int | None = None
  # Full exports can skip the expensive exact count and stop on a short page.
  include_count: bool | None = None
  # Keyset cursor: only the rows after this one in the newest-first order, and `page` is ignored. A reader that walks
  # the whole log (the full archive export) passes the last row it got; an OFFSET fetches and discards every earlier
  # row, past the statement timeout on a large company.
  after: "AuditLogCursor | None" = None


@dataclass(frozen=True, slots=True)
class AuditLogCursor:
  """A position in the newest-first (created_at, id) order: a row's own two values."""

  created_at: str
  id: str


def _filter_sql(filters: Any, params: dict[str, Any]) -> str:
  """applyAuditFilters: the filters both readers share, as SQL. to_date compares against the created_at TIMESTAMP, so
  a bare date means that day's midnight (the dashboard's long-standing behaviour). A filter value Postgres cannot
  read as the column's type is an error, as PostgREST answered one."""
  sql = ""
  if filters.action:
    sql += " AND action = :action"
    params["action"] = filters.action
  if filters.table_name:
    sql += " AND table_name = :table_name"
    params["table_name"] = filters.table_name
  if filters.record_id:
    sql += " AND record_id = CAST(:record_id AS uuid)"
    params["record_id"] = filters.record_id
  if filters.from_date:
    sql += " AND created_at >= CAST(CAST(:from_date AS text) AS timestamptz)"
    params["from_date"] = filters.from_date
  if filters.to_date:
    sql += " AND created_at <= CAST(CAST(:to_date AS text) AS timestamptz)"
    params["to_date"] = filters.to_date
  return sql


def _after_cursor_sql(cursor: AuditLogCursor, params: dict[str, Any]) -> str:
  """applyAfterCursor: rows strictly after `cursor` in the (created_at DESC, id DESC) order. The OR alone is exact but
  no index bound: a btree scan cannot start from an OR across two columns. The redundant `created_at <= ts` is the
  bound it starts from; the OR then only drops the rows sharing the cursor's timestamp."""
  params["cursor_ts"] = cursor.created_at
  params["cursor_id"] = cursor.id
  ts, id_ = "CAST(CAST(:cursor_ts AS text) AS timestamptz)", "CAST(CAST(:cursor_id AS text) AS uuid)"
  return f" AND created_at <= {ts} AND (created_at < {ts} OR (created_at = {ts} AND id < {id_}))"


async def get_audit_log(session: AsyncSession, company_id: UUID | str, filters: AuditLogFilters | None = None) -> tuple[list[dict[str, Any]], int]:
  """getAuditLog: one page of the company's audit log, newest first (created_at, then id, descending), and the exact
  count of matching rows; 0 for the count when `include_count` is False (full exports). Page defaults to 1, page
  size to 50. A failed read raises `Failed to fetch audit log: <message>`."""
  filters = filters or AuditLogFilters()
  page = filters.page if filters.page is not None else 1
  page_size = filters.page_size if filters.page_size is not None else 50
  include_count = filters.include_count if filters.include_count is not None else True
  offset = 0 if filters.after else (page - 1) * page_size

  params: dict[str, Any] = {"company_id": str(company_id), "limit": page_size, "offset": offset}
  where = "company_id = CAST(:company_id AS uuid)" + _filter_sql(filters, params)
  if filters.after:
    where += _after_cursor_sql(filters.after, params)
  try:
    async with session.begin_nested():
      rows = (
        (await session.execute(text(f"SELECT * FROM audit_log WHERE {where} ORDER BY created_at DESC, id DESC LIMIT :limit OFFSET :offset"), params))
        .mappings()
        .all()
      )
      count = 0
      if include_count:
        count_params = {k: v for k, v in params.items() if k not in ("limit", "offset")}
        count = (await session.execute(text(f"SELECT count(*) FROM audit_log WHERE {where}"), count_params)).scalar_one()
  except DBAPIError as e:
    raise RuntimeError(f"Failed to fetch audit log: {pg_error_message(e)}") from e
  return [pg_row(row) for row in rows], int(count)


@dataclass(frozen=True, slots=True)
class AuditLogPageFilters:
  action: str | None = None
  table_name: str | None = None
  record_id: str | None = None
  from_date: str | None = None
  to_date: str | None = None
  cursor: str | None = None
  limit: int | None = None


async def list_audit_log_page(ctx: OperationContext, filters: AuditLogPageFilters) -> OperationOutcome:
  """listAuditLogPage: one page of the company's audit log for the v1 door (GET /api/v1/.../audit-trail), newest
  first, keyset on (created_at, id) descending, with the same filters as get_audit_log. A cursor that does not decode
  starts over (v1 convention). `{entries, next_cursor}`; REPORT_GENERATION_FAILED on a failed read."""
  limit = filters.limit if filters.limit is not None else 50
  decoded = public_v1.decode_default_cursor(filters.cursor)
  params: dict[str, Any] = {"company_id": str(ctx.company_id), "limit": limit + 1}
  where = "company_id = CAST(:company_id AS uuid)" + _filter_sql(filters, params)
  if decoded:
    where += _after_cursor_sql(AuditLogCursor(created_at=decoded["ts"], id=decoded["id"]), params)
  try:
    async with ctx.session.begin_nested():
      rows = (await ctx.session.execute(text(f"SELECT * FROM audit_log WHERE {where} ORDER BY created_at DESC, id DESC LIMIT :limit"), params)).mappings().all()
  except DBAPIError as e:
    ctx.log.error("audit log page read failed", error=pg_error_message(e))  # noqa: TRY400 - the TS log.error
    return OperationOutcome(ok=False, code="REPORT_GENERATION_FAILED")
  entries = [pg_row(row) for row in rows]
  page = entries[:limit]
  last = page[-1] if page else None
  return OperationOutcome(
    ok=True,
    data={"entries": page, "next_cursor": public_v1.encode_default_cursor(last) if len(entries) > limit and last else None},
  )
