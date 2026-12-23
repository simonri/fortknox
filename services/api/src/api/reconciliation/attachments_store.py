"""The account_reconciliation_attachments table, read and written in one place (port of
src/lib/reconciliation/attachments-store.ts). Pure storage rows: the file bytes live in the documents bucket and are
handled by attachments.py, so the pärm and the archive can list underlag without touching the bucket.

Accounted ran these on the caller's RLS client. The SELECT policy (company members) is the company scope plus the
explicit company filter. The INSERT and UPDATE policies only let an owner, admin or member of the company write, and the
INSERT one only in the caller's own name (uploaded_by = auth.uid()); the port checks the same predicate against the
session's acting user (app.current_user_id()), PLAN 4.2 permission checks. A session without a user is the service
role, which RLS did not filter. An INSERT the policy refused failed with PostgREST's row-level-security message; an
UPDATE it filtered matched no row.

Each statement runs in a savepoint, so a refused write surfaces as the TS's thrown error and the request's transaction
goes on, as each PostgREST call was its own transaction.
"""

from datetime import UTC, datetime
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message, pg_value
from api.reconciliation.schemas import ReconciliationAttachment

_COLUMNS = ", ".join(
  (
    "id, account_key, through_date, file_name, mime_type, size_bytes, storage_bucket, storage_path, sha256, note",
    "uploaded_by, uploaded_at, removed_at, removed_by, removed_reason",
  )
)

# The policies' writer predicate: the caller is an owner, admin or member of the row's company. No user = service role.
_CALLER_MAY_WRITE = """
  (app.current_user_id() IS NULL OR company_id IN (
    SELECT cm.company_id FROM company_members cm
    WHERE cm.user_id = app.current_user_id() AND cm.role = ANY (ARRAY['owner', 'admin', 'member'])
  ))
"""

_RLS_INSERT_MESSAGE = 'new row violates row-level security policy for table "account_reconciliation_attachments"'


class AttachmentRow(ReconciliationAttachment):
  storage_bucket: str
  storage_path: str


def _js_number(value: Any) -> int | float:
  """`Number(row.size_bytes ?? 0)`: bigint columns came as JSON numbers; a string (the TS test's '12345') parses."""
  if value is None:
    return 0
  if isinstance(value, str):
    number = float(value)
    return int(number) if number.is_integer() else number
  return int(value) if isinstance(value, int) else value


def map_row(row: Any) -> AttachmentRow:
  r = {k: pg_value(v) for k, v in dict(row).items()}
  return {
    "id": r["id"],
    "account_key": r["account_key"],
    "through_date": r["through_date"],
    "file_name": r["file_name"],
    "mime_type": r["mime_type"],
    "size_bytes": _js_number(r.get("size_bytes")),  # type: ignore[typeddict-item]
    "storage_bucket": r["storage_bucket"],
    "storage_path": r["storage_path"],
    "sha256": r["sha256"],
    "note": r.get("note"),
    "uploaded_by": r["uploaded_by"],
    "uploaded_at": r["uploaded_at"],
    "removed_at": r.get("removed_at"),
    "removed_by": r.get("removed_by"),
    "removed_reason": r.get("removed_reason"),
  }


def to_public_attachment(row: AttachmentRow | dict[str, Any]) -> ReconciliationAttachment:
  """The public shape: no bucket or path (those are served through the file route)."""
  return {k: v for k, v in row.items() if k not in ("storage_bucket", "storage_path")}  # type: ignore[return-value]


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any], failure: str) -> list[AttachmentRow]:
  try:
    async with session.begin_nested():
      result = await session.execute(text(sql), params)
      rows = result.mappings().all()
  except DBAPIError as e:
    raise Exception(f"{failure}: {pg_error_message(e)}") from e
  return [map_row(r) for r in rows]


async def list_attachment_rows(
  session: AsyncSession, company_id: UUID | str, account_key: str, through_date: str, *, include_removed: bool = False
) -> list[AttachmentRow]:
  """Files for one account and balansdag, oldest first (the order they were attached)."""
  removed = "" if include_removed else "AND removed_at IS NULL"
  return await _rows(
    session,
    f"""
      SELECT {_COLUMNS} FROM account_reconciliation_attachments
      WHERE company_id = :c AND account_key = :k AND through_date = CAST(CAST(:d AS text) AS date) {removed}
      ORDER BY uploaded_at ASC
    """,
    {"c": str(company_id), "k": account_key, "d": through_date},
    "Kunde inte hämta underlag",
  )


async def list_attachment_rows_in_range(
  session: AsyncSession, company_id: UUID | str, from_: str, to: str, *, include_removed: bool = False
) -> list[AttachmentRow]:
  """Every active file with a balansdag inside [from, to], for the pärm and the archive: every one, however many. id breaks
  ties for a stable order."""
  removed = "" if include_removed else "AND removed_at IS NULL"
  return await _rows(
    session,
    f"""
      SELECT {_COLUMNS} FROM account_reconciliation_attachments
      WHERE company_id = :c AND through_date >= CAST(CAST(:f AS text) AS date) AND through_date <= CAST(CAST(:t AS text) AS date) {removed}
      ORDER BY account_key ASC, through_date ASC, uploaded_at ASC, id ASC
    """,
    {"c": str(company_id), "f": from_, "t": to},
    "Kunde inte hämta underlag",
  )


async def get_attachment_row(session: AsyncSession, company_id: UUID | str, account_key: str, attachment_id: str) -> AttachmentRow | None:
  rows = await _rows(
    session,
    f"""
      SELECT {_COLUMNS} FROM account_reconciliation_attachments
      WHERE company_id = :c AND account_key = :k AND id = CAST(CAST(:id AS text) AS uuid)
    """,
    {"c": str(company_id), "k": account_key, "id": attachment_id},
    "Kunde inte hämta underlag",
  )
  return rows[0] if rows else None


class InsertAttachmentInput(TypedDict):
  account_key: str
  through_date: str
  file_name: str
  mime_type: str
  size_bytes: int
  storage_bucket: str
  storage_path: str
  sha256: str
  note: str | None
  uploaded_by: str


async def insert_attachment_row(session: AsyncSession, company_id: UUID | str, row_input: InsertAttachmentInput | dict[str, Any]) -> AttachmentRow:
  """Insert one row and return it; a failed insert raises `Kunde inte spara underlag: <message>`. The INSERT policy
  refuses a viewer, a non-member and an upload in someone else's name."""
  allowed = await session.execute(
    text("""
      SELECT app.current_user_id() IS NULL
        OR (CAST(CAST(:u AS text) AS uuid) = app.current_user_id() AND CAST(CAST(:c AS text) AS uuid) IN (
          SELECT cm.company_id FROM company_members cm
          WHERE cm.user_id = app.current_user_id() AND cm.role = ANY (ARRAY['owner', 'admin', 'member'])
        ))
    """),
    {"u": str(row_input["uploaded_by"]), "c": str(company_id)},
  )
  if not allowed.scalar_one():
    raise Exception(f"Kunde inte spara underlag: {_RLS_INSERT_MESSAGE}")
  rows = await _rows(
    session,
    f"""
      INSERT INTO account_reconciliation_attachments
        (company_id, account_key, through_date, file_name, mime_type, size_bytes, storage_bucket, storage_path, sha256, note,
         uploaded_by)
      VALUES (:c, :account_key, CAST(CAST(:through_date AS text) AS date), :file_name, :mime_type, :size_bytes, :storage_bucket, :storage_path,
              :sha256, :note, CAST(CAST(:uploaded_by AS text) AS uuid))
      RETURNING {_COLUMNS}
    """,
    {
      "c": str(company_id),
      "account_key": row_input["account_key"],
      "through_date": row_input["through_date"],
      "file_name": row_input["file_name"],
      "mime_type": row_input["mime_type"],
      "size_bytes": row_input["size_bytes"],
      "storage_bucket": row_input["storage_bucket"],
      "storage_path": row_input["storage_path"],
      "sha256": row_input["sha256"],
      "note": row_input["note"],
      "uploaded_by": str(row_input["uploaded_by"]),
    },
    "Kunde inte spara underlag",
  )
  return rows[0]


def _now_ms() -> datetime:
  """new Date().toISOString(): the clock at millisecond precision."""
  now = datetime.now(UTC)
  return now.replace(microsecond=now.microsecond // 1000 * 1000)


async def stamp_attachment_removed(
  session: AsyncSession, company_id: UUID | str, attachment_id: str, *, removed_by: str, reason: str | None
) -> AttachmentRow | None:
  """Removal is a stamp; the row and the file stay (BFL 7 kap.). None when already removed, missing, or the caller may
  not write (the UPDATE policy filtered the row). The stamp is the server clock at the call (`new Date().toISOString()`)."""
  rows = await _rows(
    session,
    f"""
      UPDATE account_reconciliation_attachments
      SET removed_at = :at, removed_by = CAST(CAST(:by AS text) AS uuid), removed_reason = :reason
      WHERE company_id = :c AND id = CAST(CAST(:id AS text) AS uuid) AND removed_at IS NULL AND {_CALLER_MAY_WRITE}
      RETURNING {_COLUMNS}
    """,
    {"c": str(company_id), "id": attachment_id, "at": _now_ms(), "by": str(removed_by), "reason": reason},
    "Kunde inte ta bort underlag",
  )
  return rows[0] if rows else None
