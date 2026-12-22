"""The engine's journal RPCs as a service (db_objects python_service, ported early by bookkeeping.api.01):
`commit_journal_entry` (migration 20260921173226, its latest body), `next_voucher_number` (20260702093000) and
`cancel_orphaned_entry` (20260929220100); `delete_last_voucher` (20260920190000), `correct_entry_metadata`
(20260723210000) and `correct_entry_lines_inline` (20260831150000 as patched by 20260921181008 and 20260922081830) by
bookkeeping.api.02; `commit_accrual_installment` (20261113020117) and `commit_accrual_dissolution` (20261112181809) by
bookkeeping.delta.18. Only api.bookkeeping.engine calls them (PLAN 4.3).

They run in the caller's transaction. A refusal the SQL raised is raised here as RpcError with the same message and
SQLSTATE, which the engine wraps in BookkeepingDatabaseError as it wrapped the PostgREST error.

Accounted's tenant guard (an end-user JWT may only touch its own companies) maps onto the session's acting user: with
a user in the DB context the company must be one of theirs; a backend session without one is trusted, as the
service-role client was. The actor columns the SQL took from p_actor_type/p_actor_label are the DB context's.
"""

import functools
import json
import re
from collections.abc import Awaitable, Callable
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.actor_context import get_actor
from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.db import current_db_context, sanctioned
from api.common.db.statement_timeout import apply_rpc_statement_timeout


class RpcError(Exception):
  """A RAISE EXCEPTION of the ported function: its message, SQLSTATE, HINT and DETAIL (PostgREST's error.message,
  error.code, error.hint, error.details)."""

  def __init__(self, message: str, code: str = "P0001", *, hint: str | None = None, details: str | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.code = code
    self.sqlstate = code
    self.hint = hint
    self.details = details


def as_rpc_error[**P, R](fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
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


async def context_user(session: AsyncSession) -> UUID | None:
  ctx = current_db_context(session)
  return ctx.user_id if ctx is not None else None


async def _guard_member(session: AsyncSession, company_id: UUID | str) -> None:
  user_id = await context_user(session)
  if user_id is None:
    return
  member = (
    await session.execute(text("SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": str(company_id), "u": str(user_id)})
  ).scalar_one_or_none()
  if member is None:
    raise RpcError(f"unauthorized: caller is not a member of company {company_id}", "42501")


@as_rpc_error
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

  user_id = await context_user(session) or draft["user_id"]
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

  # p_actor_type / p_actor_label: the run_with_actor() scope (api.bookkeeping.actor_context), NULL outside one. The
  # SQL set the audit GUCs for its own statement only, so the COMMIT audit row carries the actor and nothing after it.
  actor = get_actor()
  if actor is not None:
    await session.execute(
      text("SELECT set_config('app.actor_type', :t, true), set_config('app.actor_label', :l, true)"), {"t": actor.type, "l": actor.label or ""}
    )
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
      "actor_type": actor.type if actor is not None else None,
      "actor_label": actor.label if actor is not None else None,
      "id": str(entry_id),
      "c": str(company_id),
    },
  )
  # A refused UPDATE rolls the savepoint back, and the GUCs with it; on success the request's own actor is back.
  if actor is not None:
    await session.execute(
      text("SELECT set_config('app.actor_type', :t, true), set_config('app.actor_label', :l, true)"),
      {"t": (ctx.actor_type if ctx is not None else None) or "", "l": (ctx.actor_label if ctx is not None else None) or ""},
    )
  return {"voucher_number": next_number}


async def _lock_accrual_draft(session: AsyncSession, company_id: UUID | str, entry_id: UUID | str, schedule_id: UUID) -> Decimal:
  """Pin what the accrual functions can post: an accrual draft of this company for this schedule, with its lines, locked
  so the lines summed are the lines posted. Returns the draft's debit total."""
  draft = (
    await session.execute(
      text("""
        SELECT 1 FROM journal_entries
         WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND status = 'draft' AND source_type = 'accrual' AND source_id = :s
           FOR UPDATE
      """),
      {"id": str(entry_id), "c": str(company_id), "s": schedule_id},
    )
  ).scalar_one_or_none()
  if draft is None:
    raise RpcError(f"Valid accrual draft not found: {entry_id}", "22023")
  return (
    await session.execute(
      text("""
        SELECT coalesce(sum(locked.debit_amount), 0)
          FROM (SELECT debit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(CAST(:id AS text) AS uuid) FOR UPDATE) AS locked
      """),
      {"id": str(entry_id)},
    )
  ).scalar_one()


@as_rpc_error
async def commit_accrual_installment(
  session: AsyncSession, company_id: UUID | str, installment_id: str, entry_id: str, commit_method: str | None = None
) -> dict[str, Any]:
  """`commit_accrual_installment(...)` (20261113020117): a periodisering month's verifikat and the month's own row
  (pending to posted) in one transaction. Returns {"outcome": "posted", "voucher_number"}, or {"outcome": "not_pending"}
  with nothing written when the month is no longer waiting. The actor is the run_with_actor() scope's."""
  # commit_journal_entry's first lock, taken before the month's row: two transactions that hold both cannot wait on each
  # other.
  await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": str(company_id)})
  # The month's row is what two posting runs, a credit and a re-plan serialise on.
  month = (
    (
      await session.execute(
        text("""
          SELECT schedule_id, status, journal_entry_id, amount FROM accrual_schedule_installments
           WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c FOR UPDATE
        """),
        {"id": str(installment_id), "c": str(company_id)},
      )
    )
    .mappings()
    .one_or_none()
  )
  if month is None or month["status"] != "pending" or month["journal_entry_id"] is not None:
    return {"outcome": "not_pending"}

  draft_debit = await _lock_accrual_draft(session, company_id, entry_id, month["schedule_id"])
  if abs(draft_debit - month["amount"]) > Decimal("0.005"):
    raise RpcError(f"Accrual installment amount {month['amount']} does not match the draft voucher total {draft_debit}", "23514")

  committed = await commit_journal_entry(session, company_id, entry_id, commit_method)
  marked = (
    await session.execute(
      text("""
        UPDATE accrual_schedule_installments
           SET status = 'posted', journal_entry_id = CAST(CAST(:je AS text) AS uuid), posted_at = now(), last_error = NULL
         WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND status = 'pending' RETURNING id
      """),
      {"je": str(entry_id), "id": str(installment_id), "c": str(company_id)},
    )
  ).all()
  # A flip that did not take must not leave the voucher posted: raising rolls the number back too.
  if not marked:
    raise RpcError(f"Accrual installment {installment_id} could not be marked posted", "23514")
  return {"outcome": "posted", **committed}


@as_rpc_error
async def commit_accrual_dissolution(
  session: AsyncSession, company_id: UUID | str, schedule_id: str, entry_id: str, installment_ids: list[str], commit_method: str | None = None
) -> dict[str, Any]:
  """`commit_accrual_dissolution(...)` (20261112181809): the one verifikat for the rest of a schedule, every pending
  month and the schedule's completion in one transaction. {"outcome": "not_pending"}, with nothing written, when the
  pending months are not exactly the ones the draft's amount was added up from."""
  await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": str(company_id)})
  params = {"s": str(schedule_id), "c": str(company_id)}
  schedule = (
    (
      await session.execute(
        text("SELECT id, status FROM accrual_schedules WHERE id = CAST(CAST(:s AS text) AS uuid) AND company_id = :c FOR UPDATE"),
        params,
      )
    )
    .mappings()
    .one_or_none()
  )
  if schedule is None or schedule["status"] != "active":
    return {"outcome": "not_pending"}

  # Every month still waiting, locked: a single month's posting, a credit and a re-plan write these rows and wait.
  pending = (
    (
      await session.execute(
        text("""
          SELECT id, journal_entry_id, amount FROM accrual_schedule_installments
           WHERE schedule_id = CAST(CAST(:s AS text) AS uuid) AND company_id = :c AND status = 'pending' FOR UPDATE
        """),
        params,
      )
    )
    .mappings()
    .all()
  )
  if not pending or any(m["journal_entry_id"] is not None for m in pending) or {str(m["id"]) for m in pending} != {str(i) for i in installment_ids}:
    return {"outcome": "not_pending"}

  amount = sum((m["amount"] for m in pending), Decimal(0))
  draft_debit = await _lock_accrual_draft(session, company_id, entry_id, schedule["id"])
  if abs(draft_debit - amount) > Decimal("0.005"):
    raise RpcError(f"The pending months add up to {amount}, the draft voucher to {draft_debit}", "23514")

  committed = await commit_journal_entry(session, company_id, entry_id, commit_method)
  marked = (
    await session.execute(
      text("""
        UPDATE accrual_schedule_installments
           SET status = 'posted', journal_entry_id = CAST(CAST(:je AS text) AS uuid), posted_at = now(), last_error = NULL
         WHERE id = ANY(:ids) AND company_id = :c AND status = 'pending' RETURNING id
      """),
      {"je": str(entry_id), "ids": [m["id"] for m in pending], "c": str(company_id)},
    )
  ).all()
  # A month that was not marked must not leave the combined voucher posted.
  if len(marked) != len(pending):
    raise RpcError(f"Accrual schedule {schedule_id}: {len(marked)} of {len(pending)} months could be marked posted", "23514")

  # Nothing is left to dissolve.
  await session.execute(
    text("UPDATE accrual_schedules SET status = 'completed' WHERE id = CAST(CAST(:s AS text) AS uuid) AND company_id = :c AND status = 'active'"), params
  )
  return {"outcome": "posted", **committed}


@as_rpc_error
async def next_voucher_number(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, series: str = "A") -> int:
  """`next_voucher_number(p_company_id, p_fiscal_period_id, p_series)`: issue the series' next number. Without a user
  in the session the sequence row is attributed to the company's creator, as the service-role path did."""
  await _guard_member(session, company_id)
  user_id = await context_user(session)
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


@as_rpc_error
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


@as_rpc_error
async def cancel_orphaned_entry(
  session: AsyncSession, company_id: UUID | str, entry_id: UUID | str, user_id: UUID | str | None = None, gap_explanation: str | None = None
) -> dict[str, Any]:
  """`cancel_orphaned_entry(p_company_id, p_entry_id, p_user_id, p_gap_explanation)`: the one door from posted to
  cancelled, for a verifikat a failed workflow created moments ago. A draft is cancelled as it is; a posted entry only
  when the acting user created and posted it within the last 15 minutes, no live verifikat references it, and its
  period is open and not behind the lock date. The gap explanation is written when the caller may author one."""
  session_user = await context_user(session)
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


# ── delete_last_voucher (migration 20260920190000, its latest body; ported by bookkeeping.api.02) ─────────────


@as_rpc_error
async def delete_last_voucher(session: AsyncSession, company_id: UUID | str, entry_id: UUID | str) -> dict[str, Any]:
  """`delete_last_voucher(p_company_id, p_entry_id)`: delete a draft, or the LAST posted verifikat of its series in an
  open period, for an owner/admin. A posted delete first reverts the registers that hang on the verifikat in the same
  transaction (refusing while an utlägg carries payout state or sits on a payslip): the utlägg, the supplier payment
  rows and the supplier invoice's paid state, and the bank lines tied to them; it restores a storno's original, hands
  a correction's bank anchors back to the corrected original (#2364), clears an opening-balance pointer, unlinks the
  documents, deletes the entry, steps the voucher sequence back and writes the audit row."""
  c = str(company_id)
  caller = await context_user(session)
  role = (
    (await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": c, "u": caller})).scalar_one_or_none()
    if caller is not None
    else None
  )
  if role is None or role not in ("owner", "admin"):
    raise RpcError("Only company owners and admins can delete vouchers")

  entry = (
    (
      await session.execute(
        text("SELECT * FROM journal_entries WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c FOR UPDATE"),
        {"id": str(entry_id), "c": c},
      )
    )
    .mappings()
    .one_or_none()
  )
  if entry is None:
    raise RpcError("Journal entry not found")
  eid = entry["id"]
  if entry["status"] not in ("posted", "draft"):
    raise RpcError(f"Only posted or draft entries can be deleted (current status: {entry['status']})")

  snapshot = (
    await session.execute(
      text("""
        SELECT to_jsonb(e) || jsonb_build_object('lines', COALESCE(
                 (SELECT jsonb_agg(to_jsonb(l)) FROM journal_entry_lines l WHERE l.journal_entry_id = e.id), '[]'::jsonb))
          FROM journal_entries e WHERE e.id = :id
      """),
      {"id": eid},
    )
  ).scalar_one()

  async def audit(description: str, old_state: Any) -> None:
    await session.execute(
      text("""
        INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, description)
        VALUES (:u, :c, 'DELETE', 'journal_entries', :id, app.current_user_id(), CAST(:old AS jsonb), :d)
      """),
      {"u": entry["user_id"], "c": c, "id": eid, "old": json.dumps(old_state), "d": description},
    )

  if entry["status"] == "draft":
    async with sanctioned(session, "gnubok.allow_delete"):
      await session.execute(text("UPDATE document_attachments SET journal_entry_id = NULL WHERE journal_entry_id = :id"), {"id": eid})
      await session.execute(text("DELETE FROM journal_entries WHERE id = :id"), {"id": eid})
      await audit(f"Deleted draft journal entry (delete_last_voucher RPC, caller: {caller})", snapshot)
    return {"deleted": True, "voucher_series": entry["voucher_series"], "voucher_number": entry["voucher_number"], "was_draft": True}

  period = (await session.execute(text("SELECT * FROM fiscal_periods WHERE id = :fp FOR UPDATE"), {"fp": entry["fiscal_period_id"]})).mappings().one_or_none()
  if period is not None and period["is_closed"]:
    raise RpcError("Cannot delete voucher in a closed fiscal period")
  if period is not None and period["locked_at"] is not None:
    raise RpcError("Cannot delete voucher in a locked fiscal period")

  series_key = {"c": c, "fp": entry["fiscal_period_id"], "s": entry["voucher_series"]}
  await session.execute(text("SELECT 1 FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = :fp AND voucher_series = :s FOR UPDATE"), series_key)
  max_voucher = (
    await session.execute(
      text("""
        SELECT MAX(voucher_number) FROM journal_entries
         WHERE company_id = :c AND fiscal_period_id = :fp AND voucher_series = :s AND status NOT IN ('cancelled', 'draft')
      """),
      series_key,
    )
  ).scalar_one()
  # plpgsql `IF a != NULL` is not true: a NULL max lets the delete through.
  if max_voucher is not None and entry["voucher_number"] != max_voucher:
    raise RpcError(
      f"Kan bara radera det sista verifikatet i serien. {entry['voucher_series']} har nummer {entry['voucher_number']} men senaste är {max_voucher}"
    )

  ref_count = (
    await session.execute(
      text("SELECT COUNT(*) FROM journal_entries WHERE company_id = :c AND status <> 'cancelled' AND (reverses_id = :id OR correction_of_id = :id)"),
      {"c": c, "id": eid},
    )
  ).scalar_one()
  if ref_count > 0:
    raise RpcError(f"Cannot delete: other entries reference this voucher ({ref_count} references)")

  # Registers that hang on this verifikat: refusals first, mutations after.
  claim_ids = [
    r[0]
    for r in await session.execute(
      text("""
        SELECT ec.id FROM expense_claims ec
         WHERE ec.company_id = :c AND (ec.journal_entry_id = :id OR (:source_type = 'expense_claim' AND ec.id = :source_id))
         FOR UPDATE
      """),
      {"c": c, "id": eid, "source_type": entry["source_type"], "source_id": entry["source_id"]},
    )
  ]
  if claim_ids:
    paid_out = (
      await session.execute(
        text("SELECT 1 FROM expense_claims WHERE id = ANY(:ids) AND (status = 'paid' OR payout_batch_id IS NOT NULL) LIMIT 1"), {"ids": claim_ids}
      )
    ).scalar_one_or_none()
    if paid_out is not None:
      raise RpcError("Verifikatet kan inte raderas: utlägget är redan utbetalt eller ligger i en utbetalning. Ångra utbetalningen först.")
    on_payslip = (
      await session.execute(text("SELECT 1 FROM salary_line_items WHERE source_expense_claim_id = ANY(:ids) LIMIT 1"), {"ids": claim_ids})
    ).scalar_one_or_none()
    if on_payslip is not None:
      raise RpcError("Verifikatet kan inte raderas: utlägget ligger på ett lönebesked. Ta bort raden från lönebeskedet först.")

  # Supplier payment rows on this entry, removed by id and kept whole in the snapshot.
  removed_payments = (
    await session.execute(
      text("""
        WITH removed AS (DELETE FROM supplier_invoice_payments sip WHERE sip.company_id = :c AND sip.journal_entry_id = :id RETURNING sip.*)
        SELECT COALESCE(jsonb_agg(to_jsonb(r)), '[]'::jsonb) FROM removed r
      """),
      {"c": c, "id": eid},
    )
  ).scalar_one()

  # Revert each invoice by exactly its removed share; a payment verifikat without a payment row (cash payment: always
  # a full payment) reverts the invoice in full.
  touched = [
    r[0]
    for r in await session.execute(
      text("""
        WITH share AS (
          SELECT (p ->> 'supplier_invoice_id')::uuid AS invoice_id, SUM((p ->> 'amount')::numeric) AS amount
            FROM jsonb_array_elements(CAST(:removed AS jsonb)) p GROUP BY 1
        ),
        target AS (
          SELECT si.id, GREATEST(ROUND(si.paid_amount - COALESCE(s.amount, si.paid_amount), 2), 0) AS new_paid
            FROM supplier_invoices si LEFT JOIN share s ON s.invoice_id = si.id
           WHERE si.company_id = :c AND (s.invoice_id IS NOT NULL OR si.payment_journal_entry_id = :id)
           FOR UPDATE OF si
        ),
        reverted AS (
          UPDATE supplier_invoices si
             SET paid_amount = t.new_paid,
                 remaining_amount = ROUND(si.total - t.new_paid, 2),
                 status = CASE
                   WHEN t.new_paid > 0 THEN 'partially_paid'
                   WHEN si.due_date IS NOT NULL AND si.due_date < CURRENT_DATE THEN 'overdue'
                   WHEN si.approved_at IS NOT NULL THEN 'approved'
                   ELSE 'registered'
                 END,
                 paid_at = CASE WHEN t.new_paid > 0 THEN si.paid_at ELSE NULL END,
                 payment_journal_entry_id = CASE WHEN si.payment_journal_entry_id = :id THEN NULL ELSE si.payment_journal_entry_id END,
                 paid_with_private_funds = CASE WHEN t.new_paid > 0 THEN si.paid_with_private_funds ELSE false END
            FROM target t
           WHERE si.id = t.id
          RETURNING si.id
        )
        SELECT id FROM reverted
      """),
      {"c": c, "id": eid, "removed": json.dumps(removed_payments)},
    )
  ]

  # Release the bank lines tied to this entry or its payment rows.
  if touched:
    await session.execute(
      text("""
        UPDATE transactions t SET journal_entry_id = NULL, supplier_invoice_id = NULL, is_business = NULL, category = NULL
         WHERE t.company_id = :c AND t.supplier_invoice_id = ANY(:touched)
           AND (t.journal_entry_id = :id OR t.id IN (
             SELECT (p ->> 'transaction_id')::uuid FROM jsonb_array_elements(CAST(:removed AS jsonb)) p WHERE p ->> 'transaction_id' IS NOT NULL
           ))
      """),
      {"c": c, "id": eid, "touched": touched, "removed": json.dumps(removed_payments)},
    )

  if claim_ids:
    await session.execute(text("DELETE FROM expense_claims WHERE company_id = :c AND id = ANY(:ids)"), {"c": c, "ids": claim_ids})

  snapshot = {
    **snapshot,
    "register_effects": {
      "removed_expense_claim_ids": [str(i) for i in claim_ids],
      "removed_supplier_payments": removed_payments,
      "reverted_supplier_invoice_ids": [str(i) for i in touched],
    },
  }

  async with sanctioned(session, "gnubok.allow_delete"):
    if entry["reverses_id"] is not None:
      await session.execute(
        text("UPDATE journal_entries SET status = 'posted', reversed_by_id = NULL WHERE id = :o AND company_id = :c"), {"o": entry["reverses_id"], "c": c}
      )

    # #2364: a correction carries the bank anchors correctEntry moved off the original; return them before the FKs
    # drop them with the row.
    if entry["correction_of_id"] is not None:
      anchor = {"c": c, "id": eid, "orig": entry["correction_of_id"]}
      await session.execute(text("UPDATE transactions SET journal_entry_id = :orig WHERE company_id = :c AND journal_entry_id = :id"), anchor)
      await session.execute(
        text("""
          DELETE FROM transaction_voucher_links l
           WHERE l.company_id = :c AND l.journal_entry_id = :id
             AND EXISTS (SELECT 1 FROM transaction_voucher_links x WHERE x.transaction_id = l.transaction_id AND x.journal_entry_id = :orig)
        """),
        anchor,
      )
      await session.execute(text("UPDATE transaction_voucher_links SET journal_entry_id = :orig WHERE company_id = :c AND journal_entry_id = :id"), anchor)

    is_period_ib = period is not None and period["opening_balance_entry_id"] == eid
    if is_period_ib:
      await session.execute(text("UPDATE fiscal_periods SET opening_balances_set = false WHERE id = :fp"), {"fp": entry["fiscal_period_id"]})
      await session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = NULL WHERE id = :fp"), {"fp": entry["fiscal_period_id"]})
    await session.execute(text("UPDATE sie_imports SET opening_balance_entry_id = NULL WHERE opening_balance_entry_id = :id"), {"id": eid})

    await session.execute(text("UPDATE document_attachments SET journal_entry_id = NULL WHERE journal_entry_id = :id"), {"id": eid})
    await session.execute(text("DELETE FROM journal_entries WHERE id = :id"), {"id": eid})
    await session.execute(
      text("UPDATE voucher_sequences SET last_number = GREATEST(last_number - 1, 0) WHERE company_id = :c AND fiscal_period_id = :fp AND voucher_series = :s"),
      series_key,
    )
    ib = " (was period IB)" if is_period_ib else ""
    await audit(f"Deleted voucher {entry['voucher_series']}{entry['voucher_number']}{ib} (delete_last_voucher RPC, caller: {caller})", snapshot)

  return {"deleted": True, "voucher_series": entry["voucher_series"], "voucher_number": entry["voucher_number"], "was_period_ib": is_period_ib}


# ── correct_entry_metadata (migration 20260723210000; ported by bookkeeping.api.02) ──────────────────────────


@as_rpc_error
async def correct_entry_metadata(
  session: AsyncSession,
  company_id: UUID | str,
  entry_id: UUID | str,
  description: str | None = None,
  entry_date: str | None = None,
  user_id: UUID | str | None = None,
) -> dict[str, Any]:
  """`correct_entry_metadata(p_company_id, p_entry_id, p_description, p_entry_date, p_user_id)`: metadata rättelse
  (BFL 5 kap 9 §) of a POSTED verifikat's description and/or date within its own period, in an open, unlocked period
  and after the company lock date, by a writer. The immutable journal_entry_rattelse_log row is written before the
  carve-out UPDATE. A signed-in caller must be a member and is the actor; p_user_id names the actor for a backend
  caller. Nothing changed answers {changed: false, log_id: null}."""
  c = str(company_id)
  session_user = await context_user(session)
  actor = str(user_id) if user_id is not None else (str(session_user) if session_user is not None else None)
  if session_user is not None:
    member = (await session.execute(text("SELECT public.caller_is_company_member(:c)"), {"c": c})).scalar_one()
    if not member:
      raise RpcError(f"unauthorized: caller is not a member of company {company_id}", "42501")
    actor = str(session_user)
  role = (
    (await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": c, "u": actor})).scalar_one_or_none()
    if actor is not None
    else None
  )
  if role is None or role not in ("owner", "admin", "member"):
    raise RpcError("Endast användare med skrivbehörighet kan rätta verifikat.")

  entry = (
    (
      await session.execute(
        text("""
          SELECT je.id, je.status, je.description, je.entry_date, je.source_type, je.fiscal_period_id, je.company_id AS entry_company_id
            FROM journal_entries je WHERE je.id = CAST(CAST(:id AS text) AS uuid) FOR UPDATE OF je
        """),
        {"id": str(entry_id)},
      )
    )
    .mappings()
    .one_or_none()
  )
  if entry is None or str(entry["entry_company_id"]) != c:
    raise RpcError("Verifikationen hittades inte.")
  if entry["status"] != "posted":
    raise RpcError("Endast bokförda verifikat kan rättas (utkast redigeras direkt).")

  trimmed = description.strip(" ") if description is not None else None
  new_desc = trimmed or entry["description"]
  new_date = date.fromisoformat(entry_date) if entry_date is not None else entry["entry_date"]
  if new_desc is not None and len(new_desc) > 500:
    raise RpcError("Beskrivningen får vara högst 500 tecken.")
  if entry["source_type"] == "storno":
    raise RpcError("Stornoverifikat kan inte rättas — rätta eller återför originalverifikatet i stället.")
  if new_date != entry["entry_date"] and entry["source_type"] in ("opening_balance", "year_end", "vat_settlement"):
    raise RpcError("Datumet på den här verifikationstypen kan inte ändras.")

  period = (
    (await session.execute(text("SELECT is_closed, locked_at, period_start, period_end FROM fiscal_periods WHERE id = :fp"), {"fp": entry["fiscal_period_id"]}))
    .mappings()
    .one_or_none()
  )
  if period is not None and (period["is_closed"] or period["locked_at"] is not None):
    raise RpcError("Perioden är stängd eller låst — använd rättelseverifikat (storno).")
  if period is not None and new_date != entry["entry_date"] and (new_date < period["period_start"] or new_date > period["period_end"]):
    span = f"{period['period_start'].isoformat()} – {period['period_end'].isoformat()}"
    raise RpcError(f'Nytt datum måste ligga inom samma bokföringsperiod ({span}). Använd "Flytta till annat datum" för att byta period.')
  lock_date = (await session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c"), {"c": c})).scalar_one_or_none()
  if lock_date is not None and (entry["entry_date"] <= lock_date or new_date <= lock_date):
    raise RpcError(f"Bokföringen är låst t.o.m. {lock_date.isoformat()} — använd rättelseverifikat (storno).")

  if new_desc == entry["description"] and new_date == entry["entry_date"]:
    return {"changed": False, "log_id": None}

  log_id = (
    await session.execute(
      text("""
        INSERT INTO journal_entry_rattelse_log
          (company_id, journal_entry_id, rattelse_type, old_description, new_description, old_entry_date, new_entry_date, actor)
        VALUES (:c, :id, 'metadata', :old_desc, :new_desc, :old_date, :new_date, CAST(:actor AS uuid))
        RETURNING id::text
      """),
      {
        "c": c,
        "id": entry["id"],
        "old_desc": entry["description"],
        "new_desc": new_desc,
        "old_date": entry["entry_date"],
        "new_date": new_date,
        "actor": actor,
      },
    )
  ).scalar_one()
  async with sanctioned(session, "gnubok.allow_metadata_rattelse"):
    await session.execute(
      text("UPDATE journal_entries SET description = :d, entry_date = :dt WHERE id = :id"), {"d": new_desc, "dt": new_date, "id": entry["id"]}
    )
  return {
    "changed": True,
    "log_id": log_id,
    "old_description": entry["description"],
    "new_description": new_desc,
    "old_entry_date": entry["entry_date"].isoformat(),
    "new_entry_date": new_date.isoformat(),
  }


# ── correct_entry_lines_inline (ported by bookkeeping.api.02) ──────────────────────────────────────────────────────
# Its latest body: migration 20260831150000, patched in place (pg_get_functiondef) by 20260921181008 (PERFORM
# lock_cash_account_company before the line changes) and 20260922081830 (the v_bank_origin_unlinked guard).

_STORNO = "använd rättelseverifikat (storno)."
_ANCHORED = "Raden mot konto {} kan inte ändras: verifikationen är kopplad till en banktransaktion eller betalning. Använd rättelseverifikat (storno)."


def _numeric_text(value: Any) -> str:
  """`round(x, 2)` rendered by RAISE's %: the numeric's text, two decimals."""
  return str(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


@as_rpc_error
async def correct_entry_lines_inline(
  session: AsyncSession,
  company_id: UUID | str,
  entry_id: UUID | str,
  strike_line_ids: list[UUID | str] | None,
  new_lines: list[dict[str, Any]] | None = None,
  user_id: UUID | str | None = None,
) -> dict[str, Any]:
  """`correct_entry_lines_inline(p_company_id, p_entry_id, p_strike_line_ids, p_new_lines, p_user_id)`: inline
  rättelse (BFL 5 kap 5 §) of a POSTED verifikat in an open, unlocked period after the company lock date, by a
  writer: strike lines of the entry and add SEK replacement lines (at most 100) so that it still balances with at
  least two lines and changes something. A verifikat anchored to a bank row or a payment may only be corrected so the
  bank account keeps matching the bank (reskontra sides stay net-preserving). The immutable journal_entry_rattelse_log
  row records the struck and added lines. A signed-in caller must be a member and is the actor; p_user_id names the
  actor for a backend caller. Returns {log_id, struck_count, added_count, total_debit, total_credit}.

  The SQL's casts, the jsonb keys of the no-change check and the reconciliation sums run as SQL, as the function did."""
  c = str(company_id)
  session_user = await context_user(session)
  actor = str(user_id) if user_id is not None else (str(session_user) if session_user is not None else None)
  if session_user is not None:
    member = (await session.execute(text("SELECT public.caller_is_company_member(:c)"), {"c": c})).scalar_one()
    if not member:
      raise RpcError(f"unauthorized: caller is not a member of company {company_id}", "42501")
    actor = str(session_user)
  role = (
    (await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": c, "u": actor})).scalar_one_or_none()
    if actor is not None
    else None
  )
  if role is None or role not in ("owner", "admin", "member"):
    raise RpcError("Endast användare med skrivbehörighet kan rätta verifikat.")

  if new_lines is None or not isinstance(new_lines, list):
    raise RpcError("Nya rader måste vara en lista.")
  strike_ids: list[str] = list(
    (
      await session.execute(
        text("SELECT ARRAY(SELECT DISTINCT unnest(COALESCE(CAST(:ids AS uuid[]), '{}'::uuid[])))::text[]"),
        {"ids": [str(i) for i in strike_line_ids] if strike_line_ids is not None else None},
      )
    ).scalar_one()
  )
  strike_count = len(strike_ids)
  if strike_count == 0 and len(new_lines) == 0:
    raise RpcError("Rättelsen måste stryka eller lägga till minst en rad.")
  if len(new_lines) > 100:
    raise RpcError("Högst 100 nya rader per rättelse.")

  await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": c})

  entry = (
    (
      await session.execute(
        text("""
          SELECT je.id, je.status, je.entry_date, je.source_type, je.fiscal_period_id, je.company_id AS entry_company_id
            FROM journal_entries je WHERE je.id = CAST(CAST(:id AS text) AS uuid) FOR UPDATE OF je
        """),
        {"id": str(entry_id)},
      )
    )
    .mappings()
    .one_or_none()
  )
  if entry is None or str(entry["entry_company_id"]) != c:
    raise RpcError("Verifikationen hittades inte.")
  if entry["status"] != "posted":
    raise RpcError("Endast bokförda verifikat kan rättas (utkast redigeras direkt).")
  if entry["source_type"] in ("storno", "year_end", "vat_settlement"):
    raise RpcError("Den här verifikationstypen kan inte rättas radvis: använd dess egen rättelsefunktion.")
  is_ob = entry["source_type"] == "opening_balance"

  period = (
    (await session.execute(text("SELECT is_closed, locked_at, opening_balance_entry_id FROM fiscal_periods WHERE id = :fp"), {"fp": entry["fiscal_period_id"]}))
    .mappings()
    .one_or_none()
  )
  if period is not None and (period["is_closed"] or period["locked_at"] is not None):
    raise RpcError(f"Perioden är stängd eller låst: {_STORNO}")
  lock_date = (await session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c"), {"c": c})).scalar_one_or_none()
  if lock_date is not None and entry["entry_date"] <= lock_date:
    raise RpcError(f"Bokföringen är låst t.o.m. {lock_date.isoformat()}: {_STORNO}")

  if is_ob:
    linked_ob = period["opening_balance_entry_id"] if period is not None else None
    if linked_ob is None or str(linked_ob) != str(entry["id"]):
      raise RpcError("Verifikationen är inte periodens aktuella ingående balans.")
    has_bokslut = (
      await session.execute(
        text("""
          SELECT EXISTS (SELECT 1 FROM journal_entries je2 WHERE je2.company_id = :c AND je2.fiscal_period_id = :fp
                                                            AND je2.source_type = 'year_end' AND je2.status = 'posted')
        """),
        {"c": c, "fp": entry["fiscal_period_id"]},
      )
    ).scalar_one()
    if has_bokslut:
      raise RpcError("Perioden har ett bokslut. Återför bokslutet innan ingående balanser kan rättas.")

  params = {"c": c, "e": entry["id"], "ids": strike_ids, "nl": json.dumps(new_lines, default=str)}
  owned = (
    await session.execute(text("SELECT count(*) FROM journal_entry_lines jel WHERE jel.journal_entry_id = :e AND jel.id = ANY (CAST(:ids AS uuid[]))"), params)
  ).scalar_one()
  if owned != strike_count:
    raise RpcError("En eller flera rader som ska strykas hör inte till verifikationen.")
  foreign = (
    await session.execute(
      text("""
        SELECT EXISTS (SELECT 1 FROM journal_entry_lines jel WHERE jel.journal_entry_id = :e AND jel.id = ANY (CAST(:ids AS uuid[]))
                                                            AND jel.currency IS NOT NULL AND jel.currency <> 'SEK')
      """),
      params,
    )
  ).scalar_one()
  if foreign:
    raise RpcError(f"Rader i utländsk valuta kan inte strykas: {_STORNO}")
  attached = (
    await session.execute(text("SELECT EXISTS (SELECT 1 FROM document_attachments da WHERE da.journal_entry_line_id = ANY (CAST(:ids AS uuid[])))"), params)
  ).scalar_one()
  if attached:
    raise RpcError(f"En rad som ska strykas har ett kopplat underlag: {_STORNO}")

  # The replacement lines, one at a time as the loop read them (a bad amount fails its cast where the loop reached it).
  new_count, new_debit, new_credit = 0, Decimal(0), Decimal(0)
  for index in range(len(new_lines)):
    acc, debit, credit = (
      await session.execute(
        text("""
          SELECT btrim(COALESCE(l ->> 'account_number', '')),
                 round(COALESCE((l ->> 'debit_amount')::numeric, 0), 2),
                 round(COALESCE((l ->> 'credit_amount')::numeric, 0), 2)
            FROM (SELECT CAST(:nl AS jsonb) -> CAST(:i AS int) AS l) x
        """),
        {"nl": params["nl"], "i": index},
      )
    ).one()
    if re.fullmatch(r"[0-9]{4}", acc) is None:
      raise RpcError(f'Ogiltigt kontonummer: "{acc}".')
    in_chart = (
      await session.execute(
        text("SELECT EXISTS (SELECT 1 FROM chart_of_accounts coa WHERE coa.company_id = :c AND coa.account_number = :a)"), {"c": c, "a": acc}
      )
    ).scalar_one()
    if not in_chart:
      raise RpcError(f"Kontot {acc} finns inte i kontoplanen.")
    if is_ob and acc[0] not in ("1", "2"):
      raise RpcError(f"Resultatkonton (klass 3-8) kan inte användas i ingående balanser (konto {acc}).")
    if debit < 0 or credit < 0:
      raise RpcError(f"Belopp kan inte vara negativa (konto {acc}).")
    if debit > 0 and credit > 0:
      raise RpcError(f"En rad kan inte ha både debet och kredit (konto {acc}).")
    if debit == 0 and credit == 0:
      raise RpcError(f"En rad måste ha ett belopp (konto {acc}).")
    new_count += 1
    new_debit += debit
    new_credit += credit

  rem_debit, rem_credit, rem_count = (
    await session.execute(
      text("""
        SELECT COALESCE(sum(jel.debit_amount), 0), COALESCE(sum(jel.credit_amount), 0), count(*)
          FROM journal_entry_lines jel WHERE jel.journal_entry_id = :e AND NOT (jel.id = ANY (CAST(:ids AS uuid[])))
      """),
      params,
    )
  ).one()
  if rem_count + new_count < 2:
    raise RpcError('Verifikationen måste ha minst två rader efter rättelsen. Använd "Återför (storno)" för att makulera hela verifikationen.')
  if abs((rem_debit + new_debit) - (rem_credit + new_credit)) >= Decimal("0.005"):
    raise RpcError(
      f"Verifikationen balanserar inte efter rättelsen (debet {_numeric_text(rem_debit + new_debit)}, kredit {_numeric_text(rem_credit + new_credit)})."
    )
  if rem_debit + new_debit < Decimal("0.005"):
    raise RpcError('Rättelsen skulle nollställa verifikationen. Använd "Återför (storno)" i stället.')

  # A rättelse must change something; the keys include the dimensions bag as canonical jsonb text.
  struck_keys, struck_json, added_keys = (
    await session.execute(
      text("""
        SELECT s.keys, s.lines, a.keys
          FROM (SELECT COALESCE(array_agg(k ORDER BY k), '{}') AS keys,
                       COALESCE(jsonb_agg(to_jsonb(jel) ORDER BY jel.sort_order), '[]'::jsonb)::text AS lines
                  FROM journal_entry_lines jel,
                       LATERAL (SELECT jel.account_number || '|' || round(jel.debit_amount, 2)::text || '|'
                                       || round(jel.credit_amount, 2)::text || '|' || COALESCE(jel.line_description, '') || '|'
                                       || COALESCE(jel.dimensions, '{}'::jsonb)::text) AS key(k)
                 WHERE jel.journal_entry_id = :e AND jel.id = ANY (CAST(:ids AS uuid[]))) s,
               (SELECT COALESCE(array_agg(k ORDER BY k), '{}') AS keys
                  FROM (SELECT btrim(l ->> 'account_number') || '|'
                               || round(COALESCE((l ->> 'debit_amount')::numeric, 0), 2)::text || '|'
                               || round(COALESCE((l ->> 'credit_amount')::numeric, 0), 2)::text || '|'
                               || COALESCE(NULLIF(btrim(COALESCE(l ->> 'line_description', '')), ''), '') || '|'
                               || COALESCE(l -> 'dimensions', '{}'::jsonb)::text AS k
                          FROM jsonb_array_elements(CAST(:nl AS jsonb)) AS l) keys) a
      """),
      params,
    )
  ).one()
  if list(struck_keys) == list(added_keys):
    raise RpcError("Rättelsen ändrar ingenting.")

  # Reconciliation guard: an entry anchored to a bank row or payment keeps its anchored side matching it.
  links = (
    (
      await session.execute(
        text("""
          SELECT EXISTS (
                   SELECT 1 FROM (
                     SELECT j.source_id AS transaction_id FROM journal_entries j
                      WHERE j.company_id = :c AND j.id = :e AND j.source_type = 'bank_transaction'
                     UNION
                     SELECT (bc ->> 'transaction_id')::uuid FROM journal_entries j, LATERAL jsonb_array_elements(j.bank_booking_context) bc
                      WHERE j.company_id = :c AND j.id = :e
                   ) origin WHERE NOT EXISTS (
                     SELECT 1 FROM transactions t WHERE t.company_id = :c AND t.id = origin.transaction_id
                       AND (t.journal_entry_id = :e OR EXISTS (
                         SELECT 1 FROM transaction_voucher_links l WHERE l.transaction_id = t.id
                           AND l.journal_entry_id = :e AND l.role = 'bank_line'))
                   )
                 ) AS bank_origin_unlinked,
                 EXISTS (SELECT 1 FROM transactions t WHERE t.journal_entry_id = :e)
                   OR EXISTS (SELECT 1 FROM transaction_voucher_links tvl WHERE tvl.journal_entry_id = :e) AS bank_anchored,
                 EXISTS (SELECT 1 FROM invoice_payments ip WHERE ip.journal_entry_id = :e) AS invoice_linked,
                 EXISTS (SELECT 1 FROM supplier_invoice_payments sp WHERE sp.journal_entry_id = :e) AS supplier_linked
        """),
        params,
      )
    )
    .mappings()
    .one()
  )
  bank_origin_unlinked = links["bank_origin_unlinked"]
  bank_linked = bank_origin_unlinked or links["bank_anchored"]
  if bank_linked or links["invoice_linked"] or links["supplier_linked"]:
    deltas = (
      await session.execute(
        text("""
          SELECT x.acc, sum(x.delta)
            FROM (SELECT jel.account_number AS acc, -(jel.debit_amount - jel.credit_amount) AS delta
                    FROM journal_entry_lines jel WHERE jel.journal_entry_id = :e AND jel.id = ANY (CAST(:ids AS uuid[]))
                  UNION ALL
                  SELECT btrim(l ->> 'account_number'),
                         round(COALESCE((l ->> 'debit_amount')::numeric, 0), 2) - round(COALESCE((l ->> 'credit_amount')::numeric, 0), 2)
                    FROM jsonb_array_elements(CAST(:nl AS jsonb)) AS l) x
           GROUP BY x.acc
        """),
        params,
      )
    ).all()
    for acc, delta in deltas:
      if abs(delta) < Decimal("0.005"):
        continue
      is_cash = bank_linked and (
        acc.startswith("19")
        or (
          await session.execute(text("SELECT EXISTS (SELECT 1 FROM cash_accounts ca WHERE ca.company_id = :c AND ca.ledger_account = :a)"), {"c": c, "a": acc})
        ).scalar_one()
      )
      if is_cash:
        if bank_origin_unlinked:
          raise RpcError(_ANCHORED.format(acc))
        anchor, post_net = (
          await session.execute(
            text("""
              SELECT (SELECT sum(x.amount)
                        FROM (SELECT COALESCE((SELECT sum(tvl.allocated_amount) FROM transaction_voucher_links tvl
                                                WHERE tvl.transaction_id = t.id AND tvl.journal_entry_id = :e AND tvl.role = 'bank_line'),
                                              t.amount) AS amount
                                FROM transactions t
                               WHERE t.company_id = :c
                                 AND (t.journal_entry_id = :e
                                      OR EXISTS (SELECT 1 FROM transaction_voucher_links tvl
                                                  WHERE tvl.transaction_id = t.id AND tvl.journal_entry_id = :e AND tvl.role = 'bank_line'))
                                 AND COALESCE((SELECT ca.ledger_account FROM cash_accounts ca WHERE ca.id = t.cash_account_id),
                                              (SELECT ca.ledger_account FROM cash_accounts ca
                                                WHERE ca.company_id = :c AND ca.is_primary ORDER BY ca.created_at LIMIT 1),
                                              '1930') = :a) x),
                     (SELECT COALESCE(sum(jel.debit_amount - jel.credit_amount), 0) FROM journal_entry_lines jel
                       WHERE jel.journal_entry_id = :e AND jel.account_number = :a AND NOT (jel.id = ANY (CAST(:ids AS uuid[]))))
                     + COALESCE((SELECT sum(round(COALESCE((l ->> 'debit_amount')::numeric, 0), 2) - round(COALESCE((l ->> 'credit_amount')::numeric, 0), 2))
                                   FROM jsonb_array_elements(CAST(:nl AS jsonb)) AS l WHERE btrim(l ->> 'account_number') = :a), 0)
            """),
            {**params, "a": acc},
          )
        ).one()
        if anchor is None:
          raise RpcError(_ANCHORED.format(acc))
        if abs(post_net - anchor) >= Decimal("0.005"):
          raise RpcError(
            f"Raden mot konto {acc} kan inte ändras så: verifikationen är kopplad till en banktransaktion på {_numeric_text(anchor)} kr, och kontots"
            + f" belopp efter rättelsen skulle bli {_numeric_text(post_net)} kr. Rättelsen måste få bankkontot att stämma med banken, annars:"
            + " använd rättelseverifikat (storno)."
          )
      elif (links["invoice_linked"] and acc.startswith("15")) or (links["supplier_linked"] and acc.startswith("24")):
        raise RpcError(_ANCHORED.format(acc))

  added_ids: list[str] = []
  async with sanctioned(session, "gnubok.allow_line_rattelse"):
    await session.execute(text("DELETE FROM journal_entry_lines WHERE journal_entry_id = :e AND id = ANY (CAST(:ids AS uuid[]))"), params)
    sort = (
      await session.execute(text("SELECT COALESCE(max(jel.sort_order), 0) FROM journal_entry_lines jel WHERE jel.journal_entry_id = :e"), params)
    ).scalar_one()
    for index in range(len(new_lines)):
      sort += 1
      # cost_center/project are GENERATED from dimensions: never inserted explicitly.
      new_id = (
        await session.execute(
          text("""
            INSERT INTO journal_entry_lines (journal_entry_id, account_number, account_id, debit_amount, credit_amount, line_description, sort_order,
                                             dimensions, currency)
            SELECT :e, btrim(l ->> 'account_number'),
                   (SELECT coa.id FROM chart_of_accounts coa WHERE coa.company_id = :c AND coa.account_number = btrim(l ->> 'account_number')
                     ORDER BY (coa.is_active IS TRUE) DESC, coa.created_at LIMIT 1),
                   round(COALESCE((l ->> 'debit_amount')::numeric, 0), 2),
                   round(COALESCE((l ->> 'credit_amount')::numeric, 0), 2),
                   NULLIF(btrim(COALESCE(l ->> 'line_description', '')), ''),
                   :sort,
                   COALESCE(l -> 'dimensions', '{}'::jsonb),
                   'SEK'
              FROM (SELECT CAST(:nl AS jsonb) -> CAST(:i AS int) AS l) x
            RETURNING id::text
          """),
          {**params, "i": index, "sort": sort},
        )
      ).scalar_one()
      added_ids.append(new_id)

  # Authoritative post-state from the table: still balanced to the öre with two lines, or everything rolls back.
  fin_debit, fin_credit, fin_count = (
    await session.execute(
      text("SELECT COALESCE(sum(debit_amount), 0), COALESCE(sum(credit_amount), 0), count(*) FROM journal_entry_lines WHERE journal_entry_id = :e"), params
    )
  ).one()
  if abs(fin_debit - fin_credit) >= Decimal("0.005") or fin_count < 2 or fin_debit < Decimal("0.005"):
    raise RpcError("Internt fel: verifikationen balanserar inte efter rättelsen: ändringen har återställts.")
  # A lock or close that committed while this ran aborts it.
  period = (
    (await session.execute(text("SELECT is_closed, locked_at FROM fiscal_periods WHERE id = :fp"), {"fp": entry["fiscal_period_id"]})).mappings().one_or_none()
  )
  if period is not None and (period["is_closed"] or period["locked_at"] is not None):
    raise RpcError(f"Perioden är stängd eller låst: {_STORNO}")

  log_id = (
    await session.execute(
      text("""
        INSERT INTO journal_entry_rattelse_log (company_id, journal_entry_id, rattelse_type, struck_lines, added_lines, actor)
        SELECT :c, :e, 'lines', CAST(:struck AS jsonb),
               (SELECT COALESCE(jsonb_agg(to_jsonb(jel) ORDER BY jel.sort_order), '[]'::jsonb) FROM journal_entry_lines jel
                 WHERE jel.id = ANY (CAST(:added AS uuid[]))),
               CAST(:actor AS uuid)
        RETURNING id::text
      """),
      {"c": c, "e": entry["id"], "struck": struck_json, "added": added_ids, "actor": actor},
    )
  ).scalar_one()
  return {
    "log_id": log_id,
    "struck_count": strike_count,
    "added_count": new_count,
    "total_debit": float(_numeric_text(fin_debit)),
    "total_credit": float(_numeric_text(fin_credit)),
  }


# ── commit_asset_disposal (bookkeeping.api.05; its latest body, migration 20260923142743) ─────────────────────────────


def numeric(value: Any) -> Decimal | None:
  """A numeric parameter as Postgres read the JSON number (None stays NULL)."""
  if value is None:
    return None
  return value if isinstance(value, Decimal) else Decimal(str(value))


@as_rpc_error
async def commit_asset_disposal(session: AsyncSession, company_id: UUID | str, entry_id: UUID | str | None, input_: dict[str, Any]) -> dict[str, Any]:
  """`commit_asset_disposal(p_company_id, p_asset_id, p_entry_id, p_fiscal_period_id, p_disposal_type, p_disposed_at,
  p_disposed_proceeds, p_proceeds_vat, p_vat_treatment, p_current_depreciation, p_jamkning_*, p_actor_type,
  p_actor_label)`: atomically post a fixed-asset disposal voucher (through commit_journal_entry, 'user_accept'), the
  disposal-date depreciation schedule and the immutable asset-register state. `input_` is CommitAssetDisposalInput.
  Returns {voucher_number} (None without a draft).

  The SQL's JWT guard (an end user must be a member who may write) is the session's acting user here: with a user in
  the DB context the company must be one they may write to; a backend session without one is trusted."""
  from api.companies.permissions import caller_can_write_company

  c = str(company_id)
  if await context_user(session) is not None and not await caller_can_write_company(session, UUID(c)):
    raise RpcError(f"unauthorized asset disposal for company {c}", "42501")

  asset_id = str(input_["asset_id"])
  fiscal_period_id = str(input_["fiscal_period_id"])
  disposal_type = input_["disposal_type"]
  disposed_at = date.fromisoformat(str(input_["disposed_at"]))
  proceeds = numeric(input_.get("disposed_proceeds"))
  proceeds_vat = numeric(input_.get("proceeds_vat"))
  vat_treatment = input_.get("vat_treatment")
  current_depreciation = numeric(input_.get("current_depreciation"))

  # Disposal metadata invariants: the RPC is independently callable, so inconsistent register metadata is refused.
  if (proceeds or 0) < 0 or (proceeds_vat or 0) < 0:
    raise RpcError("Disposal proceeds and VAT must be non-negative", "23514")
  if proceeds_vat is not None and proceeds_vat > 0 and vat_treatment is None:
    raise RpcError("Disposal VAT requires a VAT treatment", "23514")
  if proceeds_vat is not None and proceeds is not None and proceeds_vat > proceeds:
    raise RpcError("Disposal VAT cannot exceed gross proceeds", "23514")
  if disposal_type == "scrap" and (proceeds or 0) != 0:
    raise RpcError("Scrapping (utrangering) cannot carry proceeds", "23514")

  await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": c})

  asset_user_id = (
    await session.execute(
      text("SELECT user_id FROM assets WHERE id = CAST(:a AS uuid) AND company_id = :c AND disposed_at IS NULL FOR UPDATE"), {"a": asset_id, "c": c}
    )
  ).scalar_one_or_none()
  if asset_user_id is None:
    raise RpcError(f"Asset not found or already disposed: {asset_id}", "P0002")

  period = (
    (
      await session.execute(
        text("""
          SELECT period_start, is_closed, locked_at FROM fiscal_periods
           WHERE id = CAST(:fp AS uuid) AND company_id = :c AND :d BETWEEN period_start AND period_end
        """),
        {"fp": fiscal_period_id, "c": c, "d": disposed_at},
      )
    )
    .mappings()
    .one_or_none()
  )
  if period is None:
    raise RpcError("Fiscal period does not contain disposal date", "22007")
  if period["is_closed"] or period["locked_at"] is not None:
    raise RpcError("Cannot dispose asset in a locked or closed fiscal period", "23514")

  lock_date = (await session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c"), {"c": c})).scalar_one_or_none()
  if lock_date is not None and disposed_at <= lock_date:
    raise RpcError(f"Bookkeeping is locked through {lock_date.isoformat()}", "23514")

  later_posted = (
    await session.execute(
      text("""
        SELECT EXISTS (
          SELECT 1 FROM depreciation_schedules ds JOIN fiscal_periods fp ON fp.id = ds.fiscal_period_id
           WHERE ds.company_id = :c AND ds.asset_id = CAST(:a AS uuid) AND ds.journal_entry_id IS NOT NULL AND fp.period_start > :start
        )
      """),
      {"c": c, "a": asset_id, "start": period["period_start"]},
    )
  ).scalar_one()
  if later_posted:
    raise RpcError(f"Later depreciation is already posted for asset {asset_id}", "23514")

  entry_user_id = None
  if entry_id is not None:
    entry_user_id = (
      await session.execute(
        text("""
          SELECT user_id FROM journal_entries
           WHERE id = CAST(CAST(:e AS text) AS uuid) AND company_id = :c AND fiscal_period_id = CAST(:fp AS uuid) AND entry_date = :d
             AND status = 'draft' AND source_type = 'system'
           FOR UPDATE
        """),
        {"e": str(entry_id), "c": c, "fp": fiscal_period_id, "d": disposed_at},
      )
    ).scalar_one_or_none()
    if entry_user_id is None:
      raise RpcError(f"Valid disposal draft not found: {entry_id}", "P0002")
  elif abs(current_depreciation or 0) > Decimal("0.005"):
    raise RpcError("Current depreciation requires a disposal voucher", "23514")

  if (current_depreciation or 0) > Decimal("0.005"):
    schedule = (
      (
        await session.execute(
          text("SELECT id, journal_entry_id FROM depreciation_schedules WHERE asset_id = CAST(:a AS uuid) AND fiscal_period_id = CAST(:fp AS uuid) FOR UPDATE"),
          {"a": asset_id, "fp": fiscal_period_id},
        )
      )
      .mappings()
      .first()
    )
    if schedule is not None and schedule["journal_entry_id"] is not None:
      raise RpcError(f"Depreciation was posted concurrently for asset {asset_id}", "23514")
    if schedule is not None:
      await session.execute(
        text(
          "UPDATE depreciation_schedules SET planned_depreciation = :p, journal_entry_id = CAST(CAST(:e AS text) AS uuid), posted_at = now()"
          + " WHERE id = :id"
        ),
        {"p": current_depreciation, "e": str(entry_id) if entry_id is not None else None, "id": schedule["id"]},
      )
    else:
      await session.execute(
        text("""
          INSERT INTO depreciation_schedules (user_id, company_id, asset_id, fiscal_period_id, planned_depreciation, journal_entry_id, posted_at)
          VALUES (:u, :c, CAST(:a AS uuid), CAST(:fp AS uuid), :p, CAST(CAST(:e AS text) AS uuid), now())
        """),
        {
          "u": entry_user_id or asset_user_id,
          "c": c,
          "a": asset_id,
          "fp": fiscal_period_id,
          "p": current_depreciation,
          "e": str(entry_id) if entry_id is not None else None,
        },
      )

  voucher_number = None
  if entry_id is not None:
    # commit_method must be one of journal_entries_commit_method_check's values: the disposal dialog is a user accept.
    voucher_number = (await commit_journal_entry(session, c, entry_id, "user_accept", None))["voucher_number"]

  updated = (
    await session.execute(
      text("""
        UPDATE assets
           SET disposed_at = :d, disposed_proceeds = :proceeds, disposed_proceeds_vat = :vat, disposed_vat_treatment = :treatment,
               disposal_type = :type, disposal_journal_entry_id = CAST(CAST(:e AS text) AS uuid),
               jamkning_amount = :j_amount, jamkning_direction = :j_direction, jamkning_remaining_years = :j_remaining,
               jamkning_total_years = :j_total, jamkning_original_input_vat = :j_input_vat,
               jamkning_original_deduction_percent = :j_original_pct, jamkning_new_deduction_percent = :j_new_pct,
               jamkning_remaining_months = NULL, jamkning_total_months = NULL
         WHERE id = CAST(:a AS uuid) AND company_id = :c AND disposed_at IS NULL
        RETURNING id
      """),
      {
        "d": disposed_at,
        "proceeds": proceeds,
        "vat": proceeds_vat,
        "treatment": vat_treatment,
        "type": disposal_type,
        "e": str(entry_id) if entry_id is not None else None,
        "j_amount": numeric(input_.get("jamkning_amount")),
        "j_direction": input_.get("jamkning_direction"),
        "j_remaining": input_.get("jamkning_remaining_years"),
        "j_total": input_.get("jamkning_total_years"),
        "j_input_vat": numeric(input_.get("jamkning_original_input_vat")),
        "j_original_pct": numeric(input_.get("jamkning_original_deduction_percent")),
        "j_new_pct": numeric(input_.get("jamkning_new_deduction_percent")),
        "a": asset_id,
        "c": c,
      },
    )
  ).first()
  if updated is None:
    raise RpcError(f"Asset disposal lost concurrent update: {asset_id}", "40001")
  return {"voucher_number": voucher_number}


# ── import_sie_journal_entries (migration 20260910135510, set-based) ─────────────────────────────────────────


def _sie_correction_snapshots(entry_id_sql: str, rows_sql: str) -> str:
  """public.sie_correction_snapshots(p_entry_id, p_rows), inlined (its callers are the SIE RPCs): the rättelselogg
  line snapshots of #BTRANS/#RTRANS rows, in the shape correct_entry_lines_inline writes."""
  return f"""
    (SELECT COALESCE(
       jsonb_agg(
         jsonb_build_object(
           'id', gen_random_uuid(),
           'journal_entry_id', {entry_id_sql},
           'account_number', btrim(r.value->>'account_number'),
           'debit_amount', round(COALESCE((r.value->>'debit_amount')::numeric, 0), 2),
           'credit_amount', round(COALESCE((r.value->>'credit_amount')::numeric, 0), 2),
           'currency', 'SEK',
           'line_description', NULLIF(btrim(COALESCE(r.value->>'line_description', '')), ''),
           'sort_order', COALESCE((r.value->>'sort_order')::integer, r.ord::integer - 1),
           'signature', NULLIF(btrim(COALESCE(r.value->>'signature', '')), '')
         )
         ORDER BY r.ord
       ),
       '[]'::jsonb
     )
     FROM jsonb_array_elements({rows_sql}) WITH ORDINALITY AS r(value, ord)
     WHERE jsonb_typeof(r.value) = 'object')"""


_IMPORT_SIE_ENTRIES = f"""
  WITH src AS (
    SELECT e.ord, e.value AS entry, COALESCE(NULLIF(e.value->>'series', ''), 'A') AS series
    FROM jsonb_array_elements(CAST(:entries AS jsonb)) WITH ORDINALITY AS e(value, ord)
  ),
  counts AS (
    SELECT series, count(*)::integer AS cnt, min(ord) AS first_ord FROM src GROUP BY series
  ),
  reserved AS (
    INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number)
    SELECT CAST(:c AS uuid), CAST(:u AS uuid), CAST(:fp AS uuid), c.series, c.cnt
    FROM counts c
    ORDER BY c.first_ord
    ON CONFLICT (company_id, fiscal_period_id, voucher_series)
    DO UPDATE SET last_number = voucher_sequences.last_number + EXCLUDED.last_number, updated_at = now()
    RETURNING voucher_series, last_number
  ),
  numbered AS (
    SELECT s.ord, s.entry, s.series,
           (r.last_number - c.cnt + row_number() OVER (PARTITION BY s.series ORDER BY s.ord))::integer AS voucher_number
    FROM src s
    JOIN counts c ON c.series = s.series
    JOIN reserved r ON r.voucher_series = s.series
  ),
  headers AS (
    INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description,
                                 source_type, source_voucher_series, source_voucher_number, status, committed_at)
    SELECT CAST(:u AS uuid), CAST(:c AS uuid), CAST(:fp AS uuid), n.voucher_number, n.series, (n.entry->>'date')::date,
           n.entry->>'description', COALESCE(NULLIF(n.entry->>'sourceType', ''), 'import'), NULLIF(n.entry->>'sourceSeries', ''),
           CASE WHEN n.entry ? 'sourceNumber' AND n.entry->>'sourceNumber' IS NOT NULL THEN (n.entry->>'sourceNumber')::integer END,
           'posted', now()
    FROM numbered n
    ORDER BY n.ord
    RETURNING id, voucher_series, voucher_number
  ),
  placed AS (
    SELECT n.ord, n.entry, n.series, n.voucher_number, h.id
    FROM numbered n
    JOIN headers h ON h.voucher_series = n.series AND h.voucher_number = n.voucher_number
  ),
  lines AS (
    INSERT INTO journal_entry_lines (journal_entry_id, account_number, account_id, debit_amount, credit_amount, currency, line_description,
                                     sort_order, dimensions)
    SELECT p.id, l.value->>'account_number',
           CASE WHEN l.value ? 'account_id' AND l.value->>'account_id' IS NOT NULL THEN (l.value->>'account_id')::uuid END,
           COALESCE((l.value->>'debit_amount')::numeric, 0), COALESCE((l.value->>'credit_amount')::numeric, 0),
           COALESCE(NULLIF(l.value->>'currency', ''), 'SEK'), NULLIF(l.value->>'line_description', ''),
           COALESCE((l.value->>'sort_order')::integer, 0), COALESCE(l.value->'dimensions', '{{}}'::jsonb)
    FROM placed p
    CROSS JOIN LATERAL jsonb_array_elements(p.entry->'lines') WITH ORDINALITY AS l(value, ord)
    ORDER BY p.ord, l.ord
    RETURNING journal_entry_id
  ),
  corrected AS (
    SELECT p.id, p.entry,
           CASE WHEN jsonb_typeof(p.entry->'corrections'->'struck') = 'array' THEN p.entry->'corrections'->'struck' ELSE '[]'::jsonb END AS struck,
           CASE WHEN jsonb_typeof(p.entry->'corrections'->'added') = 'array' THEN p.entry->'corrections'->'added' ELSE '[]'::jsonb END AS added
    FROM placed p
    WHERE jsonb_typeof(p.entry->'corrections') = 'object'
  ),
  history AS (
    INSERT INTO journal_entry_rattelse_log (company_id, journal_entry_id, rattelse_type, struck_lines, added_lines, actor, source,
                                            sie_import_id, external_signature)
    SELECT CAST(:c AS uuid), c.id, 'lines',
           {_sie_correction_snapshots("c.id", "c.struck")},
           {_sie_correction_snapshots("c.id", "c.added")},
           NULL, 'sie_import',
           NULLIF(btrim(COALESCE(c.entry->>'sieImportId', '')), '')::uuid,
           NULLIF(btrim(COALESCE(c.entry->'corrections'->>'signature', '')), '')
    FROM corrected c
    WHERE jsonb_array_length(c.struck) > 0 OR jsonb_array_length(c.added) > 0
    RETURNING journal_entry_id
  )
  SELECT jsonb_agg(
    jsonb_build_object('id', p.id, 'sourceId', p.entry->>'sourceId', 'series', p.series, 'voucherNumber', p.voucher_number,
                       'sourceType', COALESCE(NULLIF(p.entry->>'sourceType', ''), 'import'))
    ORDER BY p.ord
  )
  FROM placed p
"""

_FIRST_UNBALANCED = """
  SELECT h."sourceId" AS source_id, COALESCE(sum(l.debit_amount), 0) AS debit, COALESCE(sum(l.credit_amount), 0) AS credit
  FROM jsonb_to_recordset(CAST(:inserted AS jsonb)) AS h(id uuid, "sourceId" text, "voucherNumber" integer)
  JOIN journal_entry_lines l ON l.journal_entry_id = h.id
  GROUP BY h.id, h."sourceId", h."voucherNumber"
  HAVING round(COALESCE(sum(l.debit_amount), 0), 2) <> round(COALESCE(sum(l.credit_amount), 0), 2)
      OR round(COALESCE(sum(l.debit_amount), 0), 2) <= 0
  ORDER BY h."voucherNumber"
  LIMIT 1
"""

_FOREIGN_SIE_IMPORT = """
  SELECT c.sie_import_id
  FROM (
    SELECT NULLIF(btrim(COALESCE(e.value->>'sieImportId', '')), '')::uuid AS sie_import_id
    FROM jsonb_array_elements(CAST(:entries AS jsonb)) AS e(value)
    WHERE jsonb_typeof(e.value->'corrections') = 'object'
      AND ((jsonb_typeof(e.value->'corrections'->'struck') = 'array' AND jsonb_array_length(e.value->'corrections'->'struck') > 0)
        OR (jsonb_typeof(e.value->'corrections'->'added') = 'array' AND jsonb_array_length(e.value->'corrections'->'added') > 0))
  ) c
  WHERE c.sie_import_id IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM sie_imports si WHERE si.id = c.sie_import_id AND si.company_id = CAST(:c AS uuid))
  LIMIT 1
"""


def _payload_json(value: Any) -> str:
  """The p_entries jsonb as PostgREST sent it: a Decimal goes in as its exact numeric text (the SQL reads every
  amount through ->> and ::numeric), any other non-JSON value as its string."""

  def default(v: Any) -> Any:
    return str(v)

  return json.dumps(value, default=default)


def _numeric_text_of(value: Any) -> str:
  """A numeric as Postgres prints it in a RAISE (numeric's text form)."""
  return format(Decimal(value), "f") if value is not None else ""


@as_rpc_error
async def import_sie_journal_entries(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, fiscal_period_id: UUID | str, entries: Any
) -> dict[str, Any]:
  """`import_sie_journal_entries(p_company_id, p_user_id, p_fiscal_period_id, p_entries)`: post a batch of SIE #VER
  verifikat atomically. Each series reserves a contiguous block of numbers from voucher_sequences, the headers go in
  as posted with their lines, #BTRANS/#RTRANS correction history lands as one sie_import rättelselogg row per
  voucher, and every inserted voucher must balance (debit = credit > 0), else the whole batch rolls back naming the
  source voucher. Returns {inserted_entries, skipped_duplicates: [], validation_errors: []}.

  The SQL's JWT guard maps onto the session's acting user: a signed-in caller must be a member and be p_user_id; a
  backend session without one is trusted (the service-role path). The write-role gate is the database's (a viewer's
  voucher_sequences write is refused with 42501), as it was for the definer function."""
  if not isinstance(entries, list):
    raise RpcError("p_entries must be a JSON array")
  await apply_rpc_statement_timeout(session, "import_sie_journal_entries")
  c, u, fp = str(company_id), str(user_id), str(fiscal_period_id)

  session_user = await context_user(session)
  if session_user is not None:
    member = (await session.execute(text("SELECT public.caller_is_company_member(:c)"), {"c": c})).scalar_one()
    if not member:
      raise RpcError(f"unauthorized: caller is not a member of company {company_id}", "42501")
    if str(session_user) != u:
      raise RpcError("unauthorized: p_user_id must match auth.uid()", "42501")

  owned = (await session.execute(text("SELECT 1 FROM fiscal_periods WHERE id = CAST(:fp AS uuid) AND company_id = :c"), {"fp": fp, "c": c})).first()
  if owned is None:
    raise RpcError(f"fiscal period {fiscal_period_id} does not belong to company {company_id}", "42501")

  if len(entries) == 0:
    return {"inserted_entries": [], "skipped_duplicates": [], "validation_errors": []}

  # Shape check before any write: every entry carries a non-empty lines array (the first offender, in payload order).
  for entry in entries:
    lines = entry.get("lines") if isinstance(entry, dict) else None
    if not isinstance(lines, list) or len(lines) == 0:
      source = entry.get("sourceId") if isinstance(entry, dict) else None
      raise RpcError(f"SIE journal entry {source if source is not None else '<unknown>'} has no lines")

  payload = _payload_json(entries)
  # Correction provenance is caller-supplied: every sieImportId on an entry with #BTRANS/#RTRANS rows must be this
  # company's own sie_imports row (a malformed uuid raises on the cast, rolling the batch back).
  foreign = (await session.execute(text(_FOREIGN_SIE_IMPORT), {"entries": payload, "c": c})).first()
  if foreign is not None:
    raise RpcError(f"sie import {foreign[0]} does not belong to company {company_id}", "42501")

  inserted = (await session.execute(text(_IMPORT_SIE_ENTRIES), {"entries": payload, "c": c, "u": u, "fp": fp})).scalar_one()

  bad = (await session.execute(text(_FIRST_UNBALANCED), {"inserted": json.dumps(inserted or [])})).first()
  if bad is not None:
    source = bad.source_id if bad.source_id is not None else "<unknown>"
    raise RpcError(f"SIE journal entry {source} is unbalanced (debit {_numeric_text_of(bad.debit)}, credit {_numeric_text_of(bad.credit)})")

  return {"inserted_entries": inserted or [], "skipped_duplicates": [], "validation_errors": []}
