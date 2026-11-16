"""The engine's journal RPCs as a service (db_objects python_service, ported early by bookkeeping.api.01):
`commit_journal_entry` (migration 20260921173226, its latest body), `next_voucher_number` (20260702093000) and
`cancel_orphaned_entry` (20260929220100). Only api.bookkeeping.engine calls them (PLAN 4.3).

They run in the caller's transaction. A refusal the SQL raised is raised here as RpcError with the same message and
SQLSTATE, which the engine wraps in BookkeepingDatabaseError as it wrapped the PostgREST error.

Accounted's tenant guard (an end-user JWT may only touch its own companies) maps onto the session's acting user: with
a user in the DB context the company must be one of theirs; a backend session without one is trusted, as the
service-role client was. The actor columns the SQL took from p_actor_type/p_actor_label are the DB context's.
"""

import functools
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.db import current_db_context, sanctioned


class RpcError(Exception):
  """A RAISE EXCEPTION of the ported function: its message and SQLSTATE (PostgREST's error.message / error.code)."""

  def __init__(self, message: str, code: str = "P0001") -> None:
    super().__init__(message)
    self.message = message
    self.code = code
    self.sqlstate = code


def _as_rpc_error[**P, R](fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
  """The function runs atomically in a savepoint, as the RPC ran as one statement; a statement the database refused
  surfaces as the function's own error (message and SQLSTATE), as PostgREST answered a RAISE inside the RPC. An
  RpcError raised by the body rolls the savepoint back too."""

  @functools.wraps(fn)
  async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
    session = args[0]
    assert isinstance(session, AsyncSession)
    try:
      # A savepoint: the function either applies whole or not at all, and the caller's transaction goes on.
      async with session.begin_nested():
        return await fn(*args, **kwargs)
    except DBAPIError as e:
      raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e

  return wrapper


async def _context_user(session: AsyncSession) -> UUID | None:
  ctx = current_db_context(session)
  return ctx.user_id if ctx is not None else None


async def _guard_member(session: AsyncSession, company_id: UUID | str) -> None:
  user_id = await _context_user(session)
  if user_id is None:
    return
  member = (
    await session.execute(text("SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": str(company_id), "u": str(user_id)})
  ).scalar_one_or_none()
  if member is None:
    raise RpcError(f"unauthorized: caller is not a member of company {company_id}", "42501")


@_as_rpc_error
async def commit_journal_entry(
  session: AsyncSession,
  company_id: UUID | str,
  entry_id: UUID | str,
  commit_method: str | None = None,
  rubric_version: str | None = None,
) -> dict[str, int]:
  """`commit_journal_entry(...)`: post a draft with the next number of its series, atomically (the sequence row and
  the entry update in one transaction; a refused post rolls the sequence back with it). Returns {voucher_number}.

  The SQL's JWT tenant guard has no Fortknox counterpart (no JWT); the company lock below is the gate, refusing a
  caller who may not write to the company (CASH_ACCOUNT_COMPANY_WRITE_DENIED, 42501)."""
  ctx = current_db_context(session)
  # The same first lock as cash-account promotion, before the draft row.
  await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": str(company_id)})
  draft = (
    (
      await session.execute(
        text(
          "SELECT fiscal_period_id, COALESCE(voucher_series, 'A') AS series, user_id FROM journal_entries"
          + " WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND status = 'draft' FOR UPDATE"
        ),
        {"id": str(entry_id), "c": str(company_id)},
      )
    )
    .mappings()
    .one_or_none()
  )
  if draft is None:
    raise RpcError(f"Draft journal entry not found: {entry_id}")

  user_id = await _context_user(session) or draft["user_id"]
  next_number = (
    await session.execute(
      text("""
        INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number)
        VALUES (:c, :u, :fp, :series, 1)
        ON CONFLICT (company_id, fiscal_period_id, voucher_series)
        DO UPDATE SET last_number = voucher_sequences.last_number + 1, updated_at = now()
        RETURNING last_number
      """),
      {"c": str(company_id), "u": str(user_id), "fp": draft["fiscal_period_id"], "series": draft["series"]},
    )
  ).scalar_one()

  await session.execute(
    text("""
      UPDATE journal_entries
         SET voucher_number = :n, status = 'posted', commit_method = :method, rubric_version = :rubric,
             committed_actor_type = :actor_type, committed_actor_label = :actor_label
       WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
    """),
    {
      "n": next_number,
      "method": commit_method,
      "rubric": rubric_version,
      "actor_type": ctx.actor_type if ctx is not None else None,
      "actor_label": ctx.actor_label if ctx is not None else None,
      "id": str(entry_id),
      "c": str(company_id),
    },
  )
  return {"voucher_number": next_number}


@_as_rpc_error
async def next_voucher_number(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, series: str = "A") -> int:
  """`next_voucher_number(p_company_id, p_fiscal_period_id, p_series)`: issue the series' next number. Without a user
  in the session the sequence row is attributed to the company's creator, as the service-role path did."""
  await _guard_member(session, company_id)
  user_id = await _context_user(session)
  if user_id is None:
    user_id = (await session.execute(text("SELECT created_by FROM companies WHERE id = :c"), {"c": str(company_id)})).scalar_one_or_none()
  if user_id is None:
    raise RpcError(f"next_voucher_number: no attributable user for company {company_id}")
  return (
    await session.execute(
      text("""
        INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number)
        VALUES (:c, :u, :fp, :series, 1)
        ON CONFLICT (company_id, fiscal_period_id, voucher_series)
        DO UPDATE SET last_number = voucher_sequences.last_number + 1, updated_at = now()
        RETURNING last_number
      """),
      {"c": str(company_id), "u": str(user_id), "fp": str(fiscal_period_id), "series": series},
    )
  ).scalar_one()


@_as_rpc_error
async def detect_voucher_gaps(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, series: str = "A") -> list[dict[str, int]]:
  """`detect_voucher_gaps(p_company_id, p_fiscal_period_id, p_series)` (migration 20260927195505, ported early by
  bookkeeping.api.01 for the year-end readiness check): the holes in the series' used numbers, seeded with 0 so the
  numbers before the first voucher count (#3150). Drafts hold no number; every other status does. Rows
  {gap_start, gap_end} in ascending order."""
  await _guard_member(session, company_id)
  rows = (
    await session.execute(
      text("""
        WITH used AS (
          SELECT 0 AS voucher_number
          UNION ALL
          SELECT je.voucher_number FROM journal_entries je
           WHERE je.company_id = CAST(:c AS text)::uuid AND je.fiscal_period_id = CAST(:fp AS text)::uuid AND je.voucher_series = :series
             AND je.status != 'draft'
        ),
        numbered AS (
          SELECT used.voucher_number, LEAD(used.voucher_number) OVER (ORDER BY used.voucher_number) AS next_number FROM used
        )
        SELECT numbered.voucher_number + 1 AS gap_start, numbered.next_number - 1 AS gap_end
          FROM numbered
         WHERE numbered.next_number IS NOT NULL AND numbered.next_number > numbered.voucher_number + 1
         ORDER BY 1
      """),
      {"c": str(company_id), "fp": str(fiscal_period_id), "series": series},
    )
  ).all()
  return [{"gap_start": row[0], "gap_end": row[1]} for row in rows]


@_as_rpc_error
async def cancel_orphaned_entry(
  session: AsyncSession, company_id: UUID | str, entry_id: UUID | str, user_id: UUID | str | None = None, gap_explanation: str | None = None
) -> dict[str, Any]:
  """`cancel_orphaned_entry(p_company_id, p_entry_id, p_user_id, p_gap_explanation)`: the one door from posted to
  cancelled, for a verifikat a failed workflow created moments ago. A draft is cancelled as it is; a posted entry only
  when the acting user created and posted it within the last 15 minutes, no live verifikat references it, and its
  period is open and not behind the lock date. The gap explanation is written when the caller may author one."""
  session_user = await _context_user(session)
  actor = str(session_user) if session_user is not None else (str(user_id) if user_id is not None else None)
  if session_user is not None:
    writer = (
      await session.execute(
        text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"),
        {"c": str(company_id), "u": actor},
      )
    ).scalar_one_or_none()
    if writer is None or writer == "viewer":
      raise RpcError(f"cancel_orphaned_entry: no write access to company {company_id}", "42501")
  elif actor is None:
    raise RpcError("cancel_orphaned_entry: p_user_id is required for a backend caller", "22023")

  entry = (
    (
      await session.execute(
        text("""
          SELECT id, company_id, status, user_id, committed_at, committed_by, fiscal_period_id, voucher_series, voucher_number,
                 entry_date, committed_at < now() - interval '15 minutes' AS stale
            FROM journal_entries WHERE id = CAST(CAST(:id AS text) AS uuid) FOR UPDATE
        """),
        {"id": str(entry_id)},
      )
    )
    .mappings()
    .one_or_none()
  )
  if entry is None or str(entry["company_id"]) != str(company_id):
    raise RpcError(f"cancel_orphaned_entry: journal entry {entry_id} not found in company {company_id}", "P0002")
  if entry["status"] == "cancelled":
    return {"cancelled": False, "previous_status": "cancelled", "gap_recorded": False}
  if entry["status"] == "draft":
    await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id AND status = 'draft'"), {"id": entry["id"]})
    return {"cancelled": True, "previous_status": "draft", "gap_recorded": False}
  if entry["status"] != "posted":
    raise RpcError(f"cancel_orphaned_entry: a {entry['status']} journal entry cannot be cancelled (id: {entry_id})", "55000")
  if str(entry["user_id"]) != actor:
    raise RpcError(f"cancel_orphaned_entry: journal entry {entry_id} was not created by the acting user; use a storno instead", "42501")
  if entry["committed_by"] is None or str(entry["committed_by"]) != actor:
    raise RpcError(f"cancel_orphaned_entry: journal entry {entry_id} was not posted by the acting user; use a storno instead", "42501")
  if entry["committed_at"] is None or entry["stale"]:
    raise RpcError(f"cancel_orphaned_entry: journal entry {entry_id} was not posted within the last 15 minutes; use a storno instead", "55000")

  referenced = (
    await session.execute(
      text("""
        SELECT 1 FROM journal_entries r
         WHERE r.company_id = :c AND r.id <> :id AND r.status <> 'cancelled'
           AND (r.reverses_id = :id OR r.correction_of_id = :id OR r.reversed_by_id = :id)
         LIMIT 1
      """),
      {"c": str(company_id), "id": entry["id"]},
    )
  ).scalar_one_or_none()
  if referenced is not None:
    raise RpcError(f"cancel_orphaned_entry: journal entry {entry_id} is referenced by another verifikat; use a storno instead", "55000")

  period = (
    (await session.execute(text("SELECT is_closed, locked_at FROM fiscal_periods WHERE id = :fp"), {"fp": entry["fiscal_period_id"]})).mappings().one_or_none()
  )
  if period is not None and (period["is_closed"] or period["locked_at"] is not None):
    raise RpcError(f"cancel_orphaned_entry: the fiscal period of journal entry {entry_id} is closed or locked", "55000")
  lock_date = (
    await session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c"), {"c": str(company_id)})
  ).scalar_one_or_none()
  if lock_date is not None and entry["entry_date"] <= lock_date:
    raise RpcError(f"cancel_orphaned_entry: bookkeeping is locked through {lock_date.isoformat()} (journal entry {entry_id})", "55000")

  async with sanctioned(session, "gnubok.allow_posted_cancel"):
    await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id AND status = 'posted'"), {"id": entry["id"]})

  explanation = (gap_explanation or "").strip() or None
  gap_recorded = False
  if explanation is not None:
    may_author = (
      session_user is None
      or (
        await session.execute(
          text("""
          SELECT 1 FROM team_members tm JOIN companies c ON c.team_id = tm.team_id
           WHERE c.id = :c AND tm.user_id = :u AND tm.role IN ('owner', 'admin') LIMIT 1
        """),
          {"c": str(company_id), "u": actor},
        )
      ).scalar_one_or_none()
      is not None
    )
    if may_author:
      inserted = await session.execute(
        text("""
          INSERT INTO voucher_gap_explanations (company_id, user_id, fiscal_period_id, voucher_series, gap_start, gap_end, explanation)
          VALUES (:c, :u, :fp, :series, :n, :n, left(:explanation, 500))
          ON CONFLICT (company_id, fiscal_period_id, voucher_series, gap_start, gap_end) DO NOTHING
        """),
        {
          "c": str(company_id),
          "u": actor,
          "fp": entry["fiscal_period_id"],
          "series": entry["voucher_series"] or "A",
          "n": entry["voucher_number"],
          "explanation": explanation,
        },
      )
      gap_recorded = inserted.rowcount > 0

  return {
    "cancelled": True,
    "previous_status": "posted",
    "voucher_series": entry["voucher_series"],
    "voucher_number": entry["voucher_number"],
    "gap_recorded": gap_recorded,
  }
