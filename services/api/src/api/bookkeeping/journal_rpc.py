"""The engine's journal RPCs as a service (db_objects python_service, ported early by bookkeeping.api.01):
`commit_journal_entry` (migration 20260921173226, its latest body), `next_voucher_number` (20260702093000) and
`cancel_orphaned_entry` (20260929220100); `delete_last_voucher` (20260920190000) and `correct_entry_metadata`
(20260723210000) by bookkeeping.api.02. Only
api.bookkeeping.engine calls them (PLAN 4.3).

They run in the caller's transaction. A refusal the SQL raised is raised here as RpcError with the same message and
SQLSTATE, which the engine wraps in BookkeepingDatabaseError as it wrapped the PostgREST error.

Accounted's tenant guard (an end-user JWT may only touch its own companies) maps onto the session's acting user: with
a user in the DB context the company must be one of theirs; a backend session without one is trusted, as the
service-role client was. The actor columns the SQL took from p_actor_type/p_actor_label are the DB context's.
"""

import functools
import json
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.actor_context import get_actor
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


# ── delete_last_voucher (migration 20260920190000, its latest body; ported by bookkeeping.api.02) ─────────────


@_as_rpc_error
async def delete_last_voucher(session: AsyncSession, company_id: UUID | str, entry_id: UUID | str) -> dict[str, Any]:
  """`delete_last_voucher(p_company_id, p_entry_id)`: delete a draft, or the LAST posted verifikat of its series in an
  open period, for an owner/admin. A posted delete first reverts the registers that hang on the verifikat in the same
  transaction (refusing while an utlägg carries payout state or sits on a payslip): the utlägg, the supplier payment
  rows and the supplier invoice's paid state, and the bank lines tied to them; it restores a storno's original, hands
  a correction's bank anchors back to the corrected original (#2364), clears an opening-balance pointer, unlinks the
  documents, deletes the entry, steps the voucher sequence back and writes the audit row."""
  c = str(company_id)
  caller = await _context_user(session)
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


@_as_rpc_error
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
  session_user = await _context_user(session)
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
