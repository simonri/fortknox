"""Reads and writes of account_reconciliations, the sign-off history (port of src/lib/reconciliation/signoff-store.ts,
ported early by reconciliation.api.01). Rows are immutable but for the reopen stamp; the partial unique index
ux_account_reconciliations_active keeps one active sign-off per (account, date).

Accounted ran these on the caller's RLS client: members read (the company scope plus the explicit filter), only an
owner, admin or member writes, a sign-off only in the caller's own name (signed_by = auth.uid()), and there is no
DELETE policy, so this store has no delete. The write checks run against the session's acting user."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.money import round_ore
from api.reconciliation import db

# The INSERT and UPDATE policies' writer predicate (an owner, admin or member of the company); a session without a user
# is the service role, which RLS did not filter (PLAN 4.2 permission checks, as attachments_store).
_WRITER_COMPANIES = """
  SELECT cm.company_id FROM company_members cm
   WHERE cm.user_id = app.current_user_id() AND cm.role = ANY (ARRAY['owner', 'admin', 'member'])
"""
_RLS_INSERT_MESSAGE = 'new row violates row-level security policy for table "account_reconciliations"'

_COLUMNS = (
  "id, account_key, through_date, external_balance, ledger_balance, unexplained_difference, note, signed_by, signed_at, reopened_at, reopened_by, reopen_reason"
)


def _num(value: Any) -> Decimal | None:
  if value is None:
    return None
  try:
    n = Decimal(str(value))
  except ArithmeticError:
    return None
  return round_ore(n) if n.is_finite() else None


def map_signoff_row(row: dict[str, Any]) -> dict[str, Any]:
  """mapSignoffRow: the ReconciliationSignoff shape, the three amounts öre-rounded (None when not a number)."""
  return {
    "id": row["id"],
    "account_key": row["account_key"],
    "through_date": row["through_date"],
    "external_balance": _num(row.get("external_balance")),
    "ledger_balance": _num(row.get("ledger_balance")),
    "unexplained_difference": _num(row.get("unexplained_difference")),
    "note": row.get("note"),
    "signed_by": row["signed_by"],
    "signed_at": row["signed_at"],
    "reopened_at": row.get("reopened_at"),
    "reopened_by": row.get("reopened_by"),
    "reopen_reason": row.get("reopen_reason"),
  }


async def _read(session: AsyncSession, sql: str, params: dict[str, Any], message: str) -> list[dict[str, Any]]:
  try:
    async with session.begin_nested():
      return await db.rows(session, sql, params)
  except Exception as err:
    raise RuntimeError(f"{message}: {err}") from err


async def get_latest_signoffs(session: AsyncSession, company_id: Any) -> dict[str, dict[str, Any]]:
  """getLatestSignoffs: the latest active sign-off per account key, one query."""
  found = await _read(
    session,
    f"SELECT {_COLUMNS} FROM account_reconciliations WHERE company_id = CAST(:c AS uuid) AND reopened_at IS NULL ORDER BY through_date DESC",
    {"c": str(company_id)},
    "Kunde inte hämta avstämningssigneringar",
  )
  out: dict[str, dict[str, Any]] = {}
  for row in found:
    if row["account_key"] not in out:
      out[row["account_key"]] = map_signoff_row(row)
  return out


async def get_latest_signoff(session: AsyncSession, company_id: Any, account_key: str) -> dict[str, Any] | None:
  """getLatestSignoff: the account's latest active sign-off, or None."""
  found = await _read(
    session,
    f"""
    SELECT {_COLUMNS} FROM account_reconciliations
     WHERE company_id = CAST(:c AS uuid) AND account_key = :k AND reopened_at IS NULL
     ORDER BY through_date DESC LIMIT 1
    """,
    {"c": str(company_id), "k": account_key},
    "Kunde inte hämta avstämningssignering",
  )
  return map_signoff_row(found[0]) if found else None


async def get_signoff_by_id(session: AsyncSession, company_id: Any, account_key: str, signoff_id: str) -> dict[str, Any] | None:
  found = await _read(
    session,
    f"SELECT {_COLUMNS} FROM account_reconciliations WHERE company_id = CAST(:c AS uuid) AND account_key = :k AND id = CAST(:id AS uuid)",
    {"c": str(company_id), "k": account_key, "id": signoff_id},
    "Kunde inte hämta avstämningssignering",
  )
  return map_signoff_row(found[0]) if found else None


async def list_signoffs(
  session: AsyncSession, company_id: Any, account_key: str, *, limit: int | None = None, include_reopened: bool = False
) -> list[dict[str, Any]]:
  """listSignoffs: newest first (through_date, then signed_at), limit clamped to 1..200 (default 50); reopened ones
  only with include_reopened."""
  capped = min(max(limit if limit is not None else 50, 1), 200)
  reopened = "" if include_reopened else " AND reopened_at IS NULL"
  found = await _read(
    session,
    f"""
    SELECT {_COLUMNS} FROM account_reconciliations
     WHERE company_id = CAST(:c AS uuid) AND account_key = :k{reopened}
     ORDER BY through_date DESC, signed_at DESC LIMIT :lim
    """,
    {"c": str(company_id), "k": account_key, "lim": capped},
    "Kunde inte hämta avstämningssigneringar",
  )
  return [map_signoff_row(r) for r in found]


async def insert_signoff(session: AsyncSession, company_id: Any, input_: dict[str, Any]) -> dict[str, Any]:
  """insertSignoff: one sign-off row; a failed insert raises "Kunde inte spara signeringen: <db message>". The INSERT
  policy refuses a viewer, a non-member and a sign-off in someone else's name."""
  allowed = await session.execute(
    text(f"""
      SELECT app.current_user_id() IS NULL
        OR (CAST(CAST(:by AS text) AS uuid) = app.current_user_id() AND CAST(CAST(:c AS text) AS uuid) IN ({_WRITER_COMPANIES}))
    """),
    {"by": str(input_["signed_by"]), "c": str(company_id)},
  )
  if not allowed.scalar_one():
    raise RuntimeError(f"Kunde inte spara signeringen: {_RLS_INSERT_MESSAGE}")
  try:
    async with session.begin_nested():
      found = await db.rows(
        session,
        f"""
        INSERT INTO account_reconciliations (company_id, account_key, through_date, external_balance, ledger_balance,
                                             unexplained_difference, note, signed_by)
        VALUES (CAST(:c AS uuid), :k, CAST(:d AS date), :ext, :led, :unx, :note, CAST(:by AS uuid))
        RETURNING {_COLUMNS}
        """,
        {
          "c": str(company_id),
          "k": input_["account_key"],
          "d": datetime.fromisoformat(input_["through_date"]).date(),
          "ext": input_.get("external_balance"),
          "led": input_.get("ledger_balance"),
          "unx": input_.get("unexplained_difference"),
          "note": input_.get("note"),
          "by": str(input_["signed_by"]),
        },
      )
  except Exception as err:
    orig = getattr(err, "orig", None)
    raise RuntimeError(f"Kunde inte spara signeringen: {orig if orig is not None else err}") from err
  if not found:
    raise RuntimeError("Kunde inte spara signeringen: okänt fel")
  return map_signoff_row(found[0])


async def stamp_reopen(session: AsyncSession, company_id: Any, signoff_id: str, *, reopened_by: Any, reason: str | None) -> dict[str, Any] | None:
  """stampReopen: stamp an ACTIVE sign-off reopened (the Python clock, as the TS's new Date()); None when it was not
  active any more."""
  # new Date().toISOString() carries milliseconds; the stored and returned reopened_at do too.
  now = datetime.now(UTC)
  now = now.replace(microsecond=now.microsecond // 1000 * 1000)
  try:
    async with session.begin_nested():
      found = await db.rows(
        session,
        f"""
        UPDATE account_reconciliations SET reopened_at = :now, reopened_by = CAST(:by AS uuid), reopen_reason = :reason
         WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid) AND reopened_at IS NULL
           AND (app.current_user_id() IS NULL OR company_id IN ({_WRITER_COMPANIES}))
        RETURNING {_COLUMNS}
        """,
        {"now": now, "by": str(reopened_by), "reason": reason, "c": str(company_id), "id": signoff_id},
      )
  except Exception as err:
    raise RuntimeError(f"Kunde inte öppna signeringen igen: {err}") from err
  return map_signoff_row(found[0]) if found else None
