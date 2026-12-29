"""The engine's journal RPCs as a service (db_objects python_service, ported early by bookkeeping.api.01):
`commit_journal_entry` (migration 20261031150000, its latest body), `next_voucher_number` (20260702093000) and
`cancel_orphaned_entry` (20260929220100); `delete_last_voucher`, `correct_entry_metadata` and
`correct_entry_lines_inline` by bookkeeping.api.02, all at f55bc8614; `mark_entry_as_opening_balance` (20261006121003)
by import_export.tests.01; `commit_accrual_installment` (20261113020117) and
`commit_accrual_dissolution` (20261112181809) by bookkeeping.delta.18. Only api.bookkeeping.engine calls them (PLAN 4.3).

They run in the caller's transaction. A refusal the SQL raised is raised here as RpcError with the same message and
SQLSTATE, which the engine wraps in BookkeepingDatabaseError as it wrapped the PostgREST error.

Accounted's tenant guard (an end-user JWT may only touch its own companies) maps onto the session's acting user: with
a user in the DB context the company must be one of theirs; a backend session without one is trusted, as the
service-role client was. The actor columns the SQL took from p_actor_type/p_actor_label are the DB context's.
"""

import functools
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.actor_context import CommitActor, get_actor
from api.bookkeeping.booking_review import booking_review_entry_matches
from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.db import current_db_context, sanctioned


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


@asynccontextmanager
async def _audit_actor(session: AsyncSession) -> AsyncIterator[CommitActor | None]:
  """p_actor_type / p_actor_label: the run_with_actor() scope (api.bookkeeping.actor_context), None outside one. The SQL
  set the audit GUCs for its own transaction only, so the audit rows written inside the block carry the actor and
  nothing after it: on success the request's own actor is back, on a refusal the savepoint takes the GUCs with it."""
  actor = get_actor()
  if actor is None:
    yield None
    return
  set_actor = text("SELECT set_config('app.actor_type', :t, true), set_config('app.actor_label', :l, true)")
  await session.execute(set_actor, {"t": actor.type, "l": actor.label or ""})
  yield actor
  ctx = current_db_context(session)
  await session.execute(set_actor, {"t": (ctx.actor_type if ctx is not None else None) or "", "l": (ctx.actor_label if ctx is not None else None) or ""})


async def _refuse_unreviewed_commit(session: AsyncSession, company_id: UUID | str, entry_id: UUID | str, commit_method: str | None) -> None:
  """Hard blocks (accounted#130, migration 20261031150000): a draft a booking_review_rules row matches is posted only by
  a person's reviewed commit, which stamps it in this same transaction (commit_reviewed_journal_entry). An API key, an
  agent, a grant, cron, a bulk accept, a one click and the posting functions are refused, before a voucher number is
  drawn."""
  if not await booking_review_entry_matches(session, company_id, entry_id):
    return
  actor = get_actor()
  if actor is not None and actor.type == "user" and commit_method == "user_accept":
    stamped = (
      await session.execute(
        text("""
          SELECT EXISTS (SELECT 1 FROM booking_review_stamps s
                          WHERE s.journal_entry_id = CAST(CAST(:id AS text) AS uuid) AND s.company_id = :c AND s.reviewed_at = now())
        """),
        {"id": str(entry_id), "c": str(company_id)},
      )
    ).scalar_one()
    if stamped:
      return
  raise RpcError("BOOKING_REVIEW_REQUIRED: a booking review rule matches this booking, so a person books it from its review", hint="booking_review_required")


@as_rpc_error
async def commit_journal_entry(
  session: AsyncSession,
  company_id: UUID | str,
  entry_id: UUID | str,
  commit_method: str | None = None,
  rubric_version: str | None = None,
) -> dict[str, int]:
  """`commit_journal_entry(...)`: post a draft with the next number of its series, atomically (the sequence row and
  the entry update in one transaction; a refused post rolls the sequence back with it), and write its
  journal_entry.committed event in the same transaction. A draft a booking review rule matches is refused unless a
  person's reviewed commit stamped it. Returns {voucher_number}.

  The SQL's JWT tenant guard has no Fortknox counterpart (no JWT); the company lock below is the gate, refusing a
  caller who may not write to the company (CASH_ACCOUNT_COMPANY_WRITE_DENIED, 42501)."""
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

  await _refuse_unreviewed_commit(session, company_id, entry_id, commit_method)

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

  async with _audit_actor(session) as actor:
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
    # journal_entry.committed, in the transaction that posts the verifikat (20261016001100): the payload the event-bus
    # handler stores under the same dedupe_key (api.events.dedupe_key), so its later write is a no-op.
    await session.execute(
      text("""
        INSERT INTO event_log (user_id, company_id, event_type, entity_id, data, dedupe_key)
        SELECT :u, :c, 'journal_entry.committed', je.id,
               jsonb_build_object('entry', to_jsonb(je) || jsonb_build_object('lines', COALESCE(
                 (SELECT jsonb_agg(to_jsonb(l) ORDER BY l.sort_order, l.created_at, l.id)
                    FROM journal_entry_lines l WHERE l.journal_entry_id = je.id),
                 '[]'::jsonb))),
               'journal_entry.committed:' || je.id::text
          FROM journal_entries je
         WHERE je.id = CAST(CAST(:id AS text) AS uuid) AND je.company_id = :c
        ON CONFLICT (dedupe_key) DO NOTHING
      """),
      {"u": str(user_id), "c": str(company_id), "id": str(entry_id)},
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


# ── delete_last_voucher (its latest body at f55bc8614; ported by bookkeeping.api.02) ──────────────────────────


async def _restore_stornoed_original(session: AsyncSession, c: str, original_id: UUID) -> dict[str, str]:
  """Deleting a storno brings its original back as posted, and the record it books names it again: the bank row that was
  released when it was un-booked (left alone when the user ignored it, and the delete refused when it is booked again:
  the money would be booked twice), the skattekonto row, or the supplier invoice's registration pointer. Returns the
  register_effects entries of what it reanchored. Runs under gnubok.allow_delete."""
  key: dict[str, Any] = {"c": c, "o": original_id}
  original = (await session.execute(text("SELECT source_type, source_id FROM journal_entries WHERE id = :o AND company_id = :c"), key)).mappings().one_or_none()
  source_type = original["source_type"] if original is not None else None
  key["s"] = original["source_id"] if original is not None else None
  bank_row = None
  if source_type == "bank_transaction" and key["s"] is not None:
    bank_row = (
      (await session.execute(text("SELECT id, journal_entry_id, is_ignored FROM transactions WHERE id = :s AND company_id = :c FOR UPDATE"), key))
      .mappings()
      .one_or_none()
    )
  if bank_row is not None:
    elsewhere = (
      await session.execute(
        text("""
          SELECT EXISTS (SELECT 1 FROM transactions t WHERE t.id = :s AND t.journal_entry_id <> :o)
              OR EXISTS (SELECT 1 FROM transaction_voucher_links l WHERE l.transaction_id = :s AND l.journal_entry_id <> :o)
              OR EXISTS (SELECT 1 FROM invoice_payments ip WHERE ip.transaction_id = :s AND ip.journal_entry_id IS DISTINCT FROM :o)
              OR EXISTS (SELECT 1 FROM supplier_invoice_payments sp WHERE sp.transaction_id = :s AND sp.journal_entry_id IS DISTINCT FROM :o)
        """),
        key,
      )
    ).scalar_one()
    if elsewhere:
      raise RpcError(
        "Verifikatet kan inte raderas: bankraden som det makulerade verifikatet bokade är bokförd igen. Radera eller makulera den nya bokningen först."
      )

  await session.execute(text("UPDATE journal_entries SET status = 'posted', reversed_by_id = NULL WHERE id = :o AND company_id = :c"), key)

  if bank_row is not None and bank_row["journal_entry_id"] is None and not bank_row["is_ignored"]:
    # The state the booking flows leave the row in: 'uncategorized' is the column default, the verifikat the truth.
    await session.execute(
      text("""
        UPDATE transactions SET journal_entry_id = :o, is_business = true, category = 'uncategorized'
         WHERE id = :s AND company_id = :c AND journal_entry_id IS NULL
      """),
      key,
    )
    return {"reanchored_transaction_id": str(bank_row["id"])}

  # A tax account booking ('tax_account', or 'system' from before that type) names its skattekonto row in source_id. A
  # row linked elsewhere or ignored since stays as it is; another 'system' verifikat names no tax row.
  if source_type in ("tax_account", "system") and key["s"] is not None:
    tax_row = (
      await session.execute(
        text("""
          UPDATE skattekonto_transactions SET journal_entry_id = :o, suggested_journal_entry_id = NULL, suggested_at = NULL
           WHERE id = :s AND company_id = :c AND journal_entry_id IS NULL AND is_ignored = false
          RETURNING id::text
        """),
        key,
      )
    ).scalar_one_or_none()
    return {"reanchored_tax_account_row_id": tax_row} if tax_row is not None else {}

  # An invoice booked on another verifikat since, or retired ('reversed': the undo of a failed registration), stays.
  if source_type == "supplier_invoice_registered" and key["s"] is not None:
    invoice = (
      await session.execute(
        text("""
          UPDATE supplier_invoices SET registration_journal_entry_id = :o
           WHERE id = :s AND company_id = :c AND registration_journal_entry_id IS NULL AND status <> 'reversed' AND reversed_at IS NULL
          RETURNING id::text
        """),
        key,
      )
    ).scalar_one_or_none()
    return {"reanchored_supplier_invoice_id": invoice} if invoice is not None else {}
  return {}


@as_rpc_error
async def delete_last_voucher(session: AsyncSession, company_id: UUID | str, entry_id: UUID | str) -> dict[str, Any]:
  """`delete_last_voucher(p_company_id, p_entry_id)`: delete a draft, or the LAST posted verifikat of its series in an
  open period, for an owner/admin. A posted delete first reverts the registers that hang on the verifikat in the same
  transaction (refusing while an utlägg carries payout state or sits on a payslip): the utlägg, the supplier payment
  rows and the supplier invoice's paid state, and the bank lines tied to them; it restores a storno's original with the
  bank row, tax account row or supplier invoice it booked (refusing when that bank row is booked again), hands a
  correction's bank anchors (#2364), tax rows and record pointers back to the corrected original, clears an opening-balance pointer, unlinks the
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

  # A correction carries the pointer of the utlägg correct_entry moved off the original. Returned here, ahead of the
  # register checks: they read a claim that names this verifikat as its own, and this claim's is the original again.
  anchor = {"c": c, "id": eid, "orig": entry["correction_of_id"]}
  if entry["correction_of_id"] is not None:
    await session.execute(text("UPDATE expense_claims SET journal_entry_id = :orig WHERE company_id = :c AND journal_entry_id = :id"), anchor)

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

  effects: dict[str, Any] = {
    "removed_expense_claim_ids": [str(i) for i in claim_ids],
    "removed_supplier_payments": removed_payments,
    "reverted_supplier_invoice_ids": [str(i) for i in touched],
  }
  snapshot = {**snapshot, "register_effects": effects}

  async with sanctioned(session, "gnubok.allow_delete"):
    if entry["reverses_id"] is not None:
      effects.update(await _restore_stornoed_original(session, c, entry["reverses_id"]))

    # #2364: a correction carries the bank anchors correctEntry moved off the original; return them before the FKs
    # drop them with the row. It carries the pointers of the records it books the same way: the invoice, the supplier
    # invoice and the inbox item it was booked from (the utlägg went back above), and the tax account rows it took over.
    if entry["correction_of_id"] is not None:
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
      await session.execute(text("UPDATE invoices SET journal_entry_id = :orig WHERE company_id = :c AND journal_entry_id = :id"), anchor)
      await session.execute(
        text("UPDATE supplier_invoices SET registration_journal_entry_id = :orig WHERE company_id = :c AND registration_journal_entry_id = :id"), anchor
      )
      await session.execute(
        text("UPDATE invoice_inbox_items SET created_journal_entry_id = :orig WHERE company_id = :c AND created_journal_entry_id = :id"), anchor
      )
      returned = await session.execute(
        text("UPDATE skattekonto_transactions SET journal_entry_id = :orig WHERE company_id = :c AND journal_entry_id = :id RETURNING id::text"), anchor
      )
      if returned_ids := list(returned.scalars()):
        effects["returned_tax_account_row_ids"] = returned_ids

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


# ── mark_entry_as_opening_balance (latest body: migration 20261006121003; ported by import_export.tests.01) ──────────

_OPENING_BALANCE_BANK_ACCOUNTS = ("1910", "1920", "1930", "1931", "1932", "1940", "1941", "1950")


@as_rpc_error
async def mark_entry_as_opening_balance(session: AsyncSession, company_id: UUID | str, entry_id: UUID | str) -> dict[str, Any]:
  """`mark_entry_as_opening_balance(p_company_id, p_entry_id)`: re-tag a posted manual/import verifikat as an opening
  balance, for an owner/admin. Bank reconciliation leaves the whole verifikat out of the period movement by that tag, so
  it must be a bank account's IB: a 19xx line, no linked bank transaction (the feed's counterpart would be stranded), and
  dated on the first day of an open, unlocked fiscal period. Only source_type changes, and the audit row says who did it."""
  c = str(company_id)
  await _guard_member(session, company_id)
  caller = await context_user(session)
  role = (
    (await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": c, "u": caller})).scalar_one_or_none()
    if caller is not None
    else None
  )
  if role not in ("owner", "admin"):
    raise RpcError("Only company owners and admins can re-tag opening balances")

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
  if entry["status"] != "posted":
    raise RpcError(f"Only posted entries can be re-tagged as opening balance (current status: {entry['status']})")
  source_type = entry["source_type"]
  if source_type not in ("manual", "import"):
    raise RpcError(f"Only manual/import entries can be re-tagged as opening balance (current source_type: {source_type})")

  key = {"id": entry["id"], "c": c}
  has_bank_line = await session.scalar(
    text("SELECT EXISTS (SELECT 1 FROM journal_entry_lines WHERE journal_entry_id = :id AND account_number = ANY(:accounts))"),
    {"id": entry["id"], "accounts": list(_OPENING_BALANCE_BANK_ACCOUNTS)},
  )
  if not has_bank_line:
    raise RpcError("Entry does not touch a bank/cash account (19xx); refusing to tag as opening balance")
  linked = await session.scalar(
    text("""
      SELECT EXISTS (SELECT 1 FROM transactions WHERE journal_entry_id = :id AND company_id = :c)
          OR EXISTS (SELECT 1 FROM transaction_voucher_links WHERE journal_entry_id = :id AND company_id = :c)
    """),
    key,
  )
  if linked:
    raise RpcError("Entry has linked bank transactions; unlink them before re-tagging as opening balance")

  period = (
    await session.execute(text("SELECT is_closed, locked_at, period_start FROM fiscal_periods WHERE id = :fp"), {"fp": entry["fiscal_period_id"]})
  ).one()
  if entry["entry_date"] != period.period_start:
    raise RpcError(
      "Only an entry dated on the first day of its fiscal period can be re-tagged as opening balance "
      + f"(entry date {entry['entry_date']}, period start {period.period_start})"
    )
  if period.is_closed:
    raise RpcError("Cannot re-tag an entry in a closed fiscal period")
  if period.locked_at is not None:
    raise RpcError("Cannot re-tag an entry in a locked fiscal period")

  async with sanctioned(session, "gnubok.allow_source_type_retag"):
    await session.execute(text("UPDATE journal_entries SET source_type = 'opening_balance' WHERE id = :id AND company_id = :c"), key)
  await session.execute(
    text("""
      INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, description)
      VALUES (:u, :c, 'UPDATE', 'journal_entries', :id, :actor, :description)
    """),
    {
      **key,
      "u": entry["user_id"],
      "actor": caller,
      "description": f"Re-tagged source_type {source_type} -> opening_balance (mark_entry_as_opening_balance RPC, caller: {caller})",
    },
  )
  return {
    "retagged": True,
    "entry_id": str(entry["id"]),
    "previous_source_type": source_type,
    "voucher_series": entry["voucher_series"],
    "voucher_number": entry["voucher_number"],
  }


# ── correct_entry_metadata (latest body: migration 20261128170000; ported by bookkeeping.api.02) ─────────────


async def _refuse_moved_storno(session: AsyncSession, c: str, entry_id: Any) -> None:
  """A storno moved out of a locked year leaves its original 'posted': it stays as the storno reverses it, also once that
  year is unlocked or reopened. The application refuses the same (journal_entry_corrections, stornoed refusal)."""
  stornoed = (
    await session.execute(
      text("SELECT EXISTS (SELECT 1 FROM journal_entries s WHERE s.company_id = :c AND s.reverses_id = :id AND s.status = 'posted')"), {"c": c, "id": entry_id}
    )
  ).scalar_one()
  if stornoed:
    raise RpcError("Verifikationen är redan rättad med storno i en senare period. Rätta det rättade verifikatet i stället.")


async def _refuse_booked_salary_run(session: AsyncSession, c: str, entry: Any, lock_date: date | None) -> None:
  """A verifikat of a booked salary run is corrected with Korrigera lönekörning while that flow can act: the run's
  pointers do not follow a rättelse. The run is the one the verifikat's source_id names in this company, booked, with
  one of its four pointers on the verifikat. The flow reverses each posted verifikat of the run on its own date, so one
  on another date in a closed or locked period, or on or before the company lock date, stops it, and the rättelse goes
  through. The application refuses the same (own_correction_flow, refuse_salary_run)."""
  if entry["source_type"] != "salary_payment":
    return
  run_id = (
    await session.execute(
      text("""
        SELECT sr.id::text
          FROM journal_entries je JOIN salary_runs sr ON sr.company_id = :c AND sr.id = je.source_id
         WHERE je.id = :id
           AND sr.status = 'booked'
           AND je.id IN (sr.salary_entry_id, sr.avgifter_entry_id, sr.vacation_entry_id, sr.pension_entry_id)
           AND NOT EXISTS (
             SELECT 1 FROM journal_entries o LEFT JOIN fiscal_periods ofp ON ofp.id = o.fiscal_period_id
              WHERE o.company_id = :c
                AND o.id IN (sr.salary_entry_id, sr.avgifter_entry_id, sr.vacation_entry_id, sr.pension_entry_id)
                AND o.status = 'posted'
                AND o.entry_date <> :entry_date
                AND (ofp.is_closed OR ofp.locked_at IS NOT NULL OR o.entry_date <= CAST(:lock_date AS date))
           )
      """),
      {"c": c, "id": entry["id"], "entry_date": entry["entry_date"], "lock_date": lock_date},
    )
  ).scalar_one_or_none()
  if run_id is not None:
    raise RpcError(
      "Verifikatet hör till en bokförd lönekörning och rättas med Korrigera lönekörning på lönekörningen.",
      hint="salary_run_correction_own_flow",
      details=run_id,
    )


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
  await _refuse_moved_storno(session, c, entry["id"])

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
  # Asked only when the date changes: a text rättelse changes no amount and no date.
  if new_date != entry["entry_date"]:
    await _refuse_booked_salary_run(session, c, entry, lock_date)

  if new_desc == entry["description"] and new_date == entry["entry_date"]:
    return {"changed": False, "log_id": None}

  # WHO beside the uuid: the credential that relayed this rättelse, as commit_journal_entry records it for a commit.
  async with _audit_actor(session) as relay:
    log_id = (
      await session.execute(
        text("""
          INSERT INTO journal_entry_rattelse_log
            (company_id, journal_entry_id, rattelse_type, old_description, new_description, old_entry_date, new_entry_date, actor,
             actor_type, actor_label)
          VALUES (:c, :id, 'metadata', :old_desc, :new_desc, :old_date, :new_date, CAST(:actor AS uuid), :actor_type, :actor_label)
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
          "actor_type": relay.type if relay is not None else None,
          "actor_label": relay.label if relay is not None else None,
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
# Its latest body: the pinned schema's (docs/port/schema), last rebuilt by migration 20261128150000.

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
  await _refuse_moved_storno(session, c, entry["id"])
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
  await _refuse_booked_salary_run(session, c, entry, lock_date)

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
  # WHO beside the uuid: the credential that relayed this rättelse, as commit_journal_entry records it for a commit.
  async with _audit_actor(session) as relay:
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
      (await session.execute(text("SELECT is_closed, locked_at FROM fiscal_periods WHERE id = :fp"), {"fp": entry["fiscal_period_id"]}))
      .mappings()
      .one_or_none()
    )
    if period is not None and (period["is_closed"] or period["locked_at"] is not None):
      raise RpcError(f"Perioden är stängd eller låst: {_STORNO}")

    log_id = (
      await session.execute(
        text("""
          INSERT INTO journal_entry_rattelse_log (company_id, journal_entry_id, rattelse_type, struck_lines, added_lines, actor, actor_type, actor_label)
          SELECT :c, :e, 'lines', CAST(:struck AS jsonb),
                 (SELECT COALESCE(jsonb_agg(to_jsonb(jel) ORDER BY jel.sort_order), '[]'::jsonb) FROM journal_entry_lines jel
                   WHERE jel.id = ANY (CAST(:added AS uuid[]))),
                 CAST(:actor AS uuid), :actor_type, :actor_label
          RETURNING id::text
        """),
        {
          "c": c,
          "e": entry["id"],
          "struck": struck_json,
          "added": added_ids,
          "actor": actor,
          "actor_type": relay.type if relay is not None else None,
          "actor_label": relay.label if relay is not None else None,
        },
      )
    ).scalar_one()
  return {
    "log_id": log_id,
    "struck_count": strike_count,
    "added_count": new_count,
    "total_debit": float(_numeric_text(fin_debit)),
    "total_credit": float(_numeric_text(fin_credit)),
  }


# ── commit_asset_disposal (bookkeeping.api.05; its latest body at f55bc8614) ─────────────────────────────


def numeric(value: Any) -> Decimal | None:
  """A numeric parameter as Postgres read the JSON number (None stays NULL)."""
  if value is None:
    return None
  return value if isinstance(value, Decimal) else Decimal(str(value))


_UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


async def check_asset_component_split(session: AsyncSession, asset_id: str, components: Any, total: Decimal) -> list[tuple[str, Decimal]]:
  """`check_asset_component_split(p_asset_id, p_components, p_total)` (assets; helper of commit_asset_disposal and
  commit_asset_depreciation): the split names every active component of the asset once, on the opening snapshot it was
  calculated from, with non-negative amounts that sum to the total; none for an asset without components. Returns the
  (component_id, amount) pairs."""
  active = {
    str(r.id): r
    for r in await session.execute(
      text("""
        SELECT id, opening_accumulated_depreciation, opening_depreciation_date FROM asset_components
         WHERE asset_id = CAST(:a AS uuid) AND derecognised_at IS NULL
      """),
      {"a": asset_id},
    )
  }
  if not active:
    if isinstance(components, list) and components:
      raise RpcError("ASSET_COMPONENTS_CHANGED", "PT409")
    return []
  if not isinstance(components, list):
    raise RpcError("ASSET_COMPONENTS_CHANGED", "PT409")

  split: list[tuple[str, Decimal]] = []
  for item in components:
    amount = item.get("amount") if isinstance(item, dict) else None
    if (
      not isinstance(amount, int | float | Decimal)
      or isinstance(amount, bool)
      or amount < 0
      or _UUID_TEXT.fullmatch(str(item.get("component_id") or "")) is None
    ):
      raise RpcError("Invalid component split", "22023")
    split.append((str(item["component_id"]).lower(), Decimal(str(amount))))

  ids = [component_id for component_id, _ in split]
  if len(ids) != len(set(ids)) or set(ids) != set(active):
    raise RpcError("ASSET_COMPONENTS_CHANGED", "PT409")
  for item, component_id in zip(components, ids, strict=True):
    expected_date = item.get("expected_opening_date")
    if active[component_id].opening_accumulated_depreciation != (numeric(item.get("expected_opening_amount")) or 0) or active[
      component_id
    ].opening_depreciation_date != (date.fromisoformat(str(expected_date)) if expected_date is not None else None):
      raise RpcError("ASSET_OPENING_CHANGED", "PT409")

  given = sum((amount for _, amount in split), Decimal(0))
  if abs(given - total) > Decimal("0.005"):
    raise RpcError(f"Component split {given:f} does not match the depreciation total {total:f}", "23514")
  return split


@as_rpc_error
async def commit_asset_disposal(session: AsyncSession, company_id: UUID | str, entry_id: UUID | str | None, input_: dict[str, Any]) -> dict[str, Any]:
  """`commit_asset_disposal(p_company_id, p_asset_id, p_entry_id, p_fiscal_period_id, p_disposal_type, p_disposed_at,
  p_disposed_proceeds, p_proceeds_vat, p_vat_treatment, p_current_depreciation, p_jamkning_*, p_actor_type,
  p_actor_label, p_components)`: atomically post a fixed-asset disposal voucher (through commit_journal_entry,
  'user_accept'), the disposal-date depreciation schedule split over the active components, and the immutable
  asset-register state. `input_` is CommitAssetDisposalInput. Returns {voucher_number} (None without a draft).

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

  if current_depreciation is not None and current_depreciation > Decimal("0.005"):
    split = await check_asset_component_split(session, asset_id, input_.get("components"), current_depreciation)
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
      schedule_id = schedule["id"]
      await session.execute(text("DELETE FROM depreciation_schedule_components WHERE schedule_id = :id"), {"id": schedule_id})
      await session.execute(
        text(
          "UPDATE depreciation_schedules SET planned_depreciation = :p, journal_entry_id = CAST(CAST(:e AS text) AS uuid), posted_at = now()"
          + " WHERE id = :id"
        ),
        {"p": current_depreciation, "e": str(entry_id) if entry_id is not None else None, "id": schedule_id},
      )
    else:
      schedule_id = (
        await session.execute(
          text("""
            INSERT INTO depreciation_schedules (user_id, company_id, asset_id, fiscal_period_id, planned_depreciation, journal_entry_id, posted_at)
            VALUES (:u, :c, CAST(:a AS uuid), CAST(:fp AS uuid), :p, CAST(CAST(:e AS text) AS uuid), now())
            RETURNING id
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
      ).scalar_one()
    if split:
      await session.execute(
        text("""
          INSERT INTO depreciation_schedule_components (schedule_id, component_id, company_id, amount)
          VALUES (:s, CAST(:component AS uuid), :c, :amount)
        """),
        [{"s": schedule_id, "component": component_id, "c": c, "amount": amount} for component_id, amount in split],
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
