"""The fiscal-year reset RPCs as a service (db_objects python_service, ported early by bookkeeping.api.01):
`fiscal_year_reset_snapshot` (migration 20261109153200, its latest body), `get_fiscal_year_reset_eligibility` and
`reset_fiscal_year` (20260825150000). They are the only code that hard-deletes a year's journal entries, which is why
they live with the engine's module (PLAN 4.3, DECISIONS 2026-11-15).

The SQL runs statement by statement in the caller's transaction. Where the plpgsql function returned a refusal object
from inside its BEGIN ... EXCEPTION block, the deleting statements run in a savepoint here and a foreign-key or trigger
refusal rolls the savepoint back, so nothing of the year is half-deleted. `gnubok.allow_delete` is set through
`sanctioned()` for exactly that block, as the function set and cleared it.

Actor: Accounted honoured p_user_id only for a service-role caller and otherwise took auth.uid(). Fortknox has no
service-role client; the explicit `user_id` is the trusted server path's (the reset route passes the signed-in user),
and without it the session's acting user (app.current_user_id()) is used.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.db import sanctioned

_FORBIDDEN = {"ok": False, "code": "FISCAL_YEAR_RESET_FORBIDDEN"}
_NOT_FOUND = {"ok": False, "code": "FISCAL_YEAR_RESET_NOT_FOUND"}

_SNAPSHOT_SQL = text(r"""
WITH p AS (
  SELECT id, name, period_start, period_end, is_closed, locked_at, closing_entry_id, opening_balance_entry_id, import_hold
    FROM public.fiscal_periods
   WHERE id = :period AND company_id = :company
),
nxt AS (
  SELECT n.id, n.name, n.is_closed, n.locked_at, n.closing_entry_id, n.opening_balance_entry_id
    FROM public.fiscal_periods n, p
   WHERE n.company_id = :company
     AND n.id = COALESCE(
       (SELECT c.id FROM public.fiscal_periods c WHERE c.company_id = :company AND c.previous_period_id = :period LIMIT 1),
       (SELECT d.id FROM public.fiscal_periods d WHERE d.company_id = :company AND d.period_start = p.period_end + 1 LIMIT 1))
)
SELECT
  p.id, p.name, to_char(p.period_start, 'YYYY-MM-DD') AS period_start, to_char(p.period_end, 'YYYY-MM-DD') AS period_end,
  p.is_closed, p.locked_at IS NOT NULL AS locked, p.closing_entry_id IS NOT NULL AS has_closing_entry,
  (p.import_hold IS NOT NULL
    OR EXISTS (SELECT 1 FROM public.sie_imports WHERE company_id = :company AND fiscal_period_id = :period
                AND job_state NOT IN ('completed','undone','failed'))) AS unfinished_import,
  (EXISTS (SELECT 1 FROM public.journal_entries WHERE company_id = :company AND fiscal_period_id = :period
            AND import_batch_id IS NOT NULL)
    OR EXISTS (SELECT 1 FROM public.sie_duplicate_repair_items r JOIN public.sie_imports j ON j.id = r.import_id
                WHERE j.company_id = :company AND j.fiscal_period_id = :period)) AS retained_import_history,
  EXISTS (SELECT 1 FROM public.sie_imports WHERE company_id = :company AND fiscal_period_id = :period
           AND job_kind = 'import' AND job_state = 'completed') AS sie_import_in_place,
  (SELECT to_char(bookkeeping_locked_through, 'YYYY-MM-DD') FROM public.company_settings WHERE company_id = :company
    AND bookkeeping_locked_through IS NOT NULL AND bookkeeping_locked_through >= p.period_start) AS lock_through,
  (SELECT count(*) FROM public.arsredovisning_submissions WHERE company_id = :company AND fiscal_period_id = :period)
    + (SELECT count(*) FROM public.arsredovisning_signature_requests WHERE company_id = :company AND fiscal_period_id = :period)
    AS arsred,
  (SELECT count(*) FROM public.journal_entries outside
    WHERE outside.company_id = :company AND outside.fiscal_period_id <> :period
      AND EXISTS (SELECT 1 FROM public.journal_entries inside
                   WHERE inside.company_id = :company AND inside.fiscal_period_id = :period
                     AND inside.id IN (outside.correction_of_id, outside.reverses_id, outside.reversed_by_id))) AS xref,
  (SELECT count(*) FROM public.journal_entries
    WHERE company_id = :company AND fiscal_period_id = :period AND source_type = 'vat_settlement' AND status IN ('posted', 'reversed'))
    + (SELECT count(*) FROM public.skatteverket_api_audit_log
        WHERE company_id = :company AND outcome = 'ok' AND endpoint IN ('declaration/lock', 'declaration/submit')
          AND (redovisningsperiod IS NULL
               OR (redovisningsperiod >= to_char(p.period_start, 'YYYYMM') AND redovisningsperiod <= to_char(p.period_end, 'YYYYMM'))))
    + (SELECT count(*) FROM public.extension_data
        WHERE company_id = :company AND extension_id = 'skatteverket' AND key LIKE 'submission\_%' ESCAPE '\'
          AND (substring(key FROM 12) !~ '^[0-9]{6}$'
               OR (substring(key FROM 12) >= to_char(p.period_start, 'YYYYMM') AND substring(key FROM 12) <= to_char(p.period_end, 'YYYYMM'))))
    AS vat,
  (SELECT count(*) FROM public.agi_declarations
    WHERE company_id = :company AND (submitted_at IS NOT NULL OR status IN ('submitted', 'accepted', 'rejected'))
      AND make_date(period_year, period_month, 1) BETWEEN date_trunc('month', p.period_start)::date AND p.period_end) AS agi,
  (SELECT count(*) FROM public.rot_rut_payout_requests r
    WHERE r.company_id = :company AND r.status IN ('submitted', 'paid', 'partially_paid', 'rejected')
      AND (EXISTS (SELECT 1 FROM public.journal_entries je WHERE je.id = r.settlement_journal_entry_id AND je.fiscal_period_id = :period)
           OR EXISTS (SELECT 1 FROM public.rot_rut_payout_request_items ri
                        JOIN public.invoices inv ON inv.id = ri.invoice_id
                        JOIN public.journal_entries je ON je.id = inv.journal_entry_id
                       WHERE ri.request_id = r.id AND je.fiscal_period_id = :period))) AS rotrut,
  (SELECT count(*) FROM public.journal_entries WHERE company_id = :company AND fiscal_period_id = :period) AS vouchers,
  (SELECT count(*) FROM public.document_attachments da
    WHERE da.journal_entry_id IN (SELECT je.id FROM public.journal_entries je WHERE je.company_id = :company AND je.fiscal_period_id = :period)
       OR da.journal_entry_line_id IN (SELECT jel.id FROM public.journal_entry_lines jel JOIN public.journal_entries je ON je.id = jel.journal_entry_id
                                        WHERE je.company_id = :company AND je.fiscal_period_id = :period)) AS docs,
  nxt.id AS next_id, nxt.name AS next_name,
  (nxt.is_closed OR nxt.locked_at IS NOT NULL OR nxt.closing_entry_id IS NOT NULL) AS next_finalised,
  nxt.opening_balance_entry_id IS NOT NULL AS next_has_ob
FROM p LEFT JOIN nxt ON true
""")


async def fiscal_year_reset_snapshot(session: AsyncSession, company_id: UUID | str, period_id: UUID | str) -> dict[str, Any]:
  """`fiscal_year_reset_snapshot(p_company_id, p_period_id)`: what a reset of the year would delete and every reason
  it may not run. {ok: False, code: 'FISCAL_YEAR_RESET_NOT_FOUND'} for a period outside the company."""
  row = (await session.execute(_SNAPSHOT_SQL, {"company": str(company_id), "period": str(period_id)})).mappings().one_or_none()
  if row is None:
    return dict(_NOT_FOUND)

  blockers: list[dict[str, Any]] = []
  if row["unfinished_import"]:
    blockers.append({"code": "unfinished_import"})
  if row["retained_import_history"]:
    blockers.append({"code": "retained_import_history"})
  elif row["sie_import_in_place"]:
    # A durable import that still stands is taken out by its own undo, the storno track, before the year is reset
    # (20261109153200).
    blockers.append({"code": "sie_import_in_place"})
  if row["is_closed"]:
    blockers.append({"code": "period_closed"})
  if row["locked"]:
    blockers.append({"code": "period_locked"})
  if row["lock_through"] is not None:
    blockers.append({"code": "company_lock_date", "date": row["lock_through"]})
  if row["has_closing_entry"]:
    blockers.append({"code": "year_end_state"})
  if row["arsred"] > 0:
    blockers.append({"code": "arsredovisning_state", "count": row["arsred"]})
  # The next year blocks only once it is finalised on top of this one (locked, closed or with its own closing entry).
  if row["next_id"] is not None and row["next_finalised"]:
    blockers.append({"code": "next_year_dependency"})
  if row["xref"] > 0:
    blockers.append({"code": "cross_year_reference", "count": row["xref"]})
  if row["vat"] > 0:
    blockers.append({"code": "vat_declared", "count": row["vat"]})
  if row["agi"] > 0:
    blockers.append({"code": "agi_declared", "count": row["agi"]})
  if row["rotrut"] > 0:
    blockers.append({"code": "rot_rut_state", "count": row["rotrut"]})

  return {
    "ok": True,
    "eligible": not blockers,
    "blockers": blockers,
    "period": {"id": str(row["id"]), "name": row["name"], "period_start": row["period_start"], "period_end": row["period_end"]},
    "counts": {"vouchers": row["vouchers"], "documents_to_detach": row["docs"]},
    "next_period": None if row["next_id"] is None else {"id": str(row["next_id"]), "name": row["next_name"], "has_opening_balances": bool(row["next_has_ob"])},
  }


async def _actor(session: AsyncSession, user_id: UUID | None) -> UUID | None:
  if user_id is not None:
    return user_id
  return (await session.execute(text("SELECT app.current_user_id()"))).scalar_one_or_none()


async def _may_reset(session: AsyncSession, company_id: UUID | str, actor: UUID | None) -> bool:
  if actor is None:
    return False
  role = (
    await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": str(company_id), "u": str(actor)})
  ).scalar_one_or_none()
  return role in ("owner", "admin")


async def get_fiscal_year_reset_eligibility(session: AsyncSession, company_id: UUID, period_id: UUID, user_id: UUID | None = None) -> dict[str, Any]:
  """`get_fiscal_year_reset_eligibility(p_company_id, p_period_id, p_user_id)`: owner/admin only, then the snapshot."""
  actor = await _actor(session, user_id)
  if not await _may_reset(session, company_id, actor):
    return dict(_FORBIDDEN)
  return await fiscal_year_reset_snapshot(session, company_id, period_id)


# Every verifikat of the year, archived in full (accounts, amounts, line text, dimensions) as company-scoped
# RESET_SNAPSHOT rows before the delete (BFL 7 kap, BFNAR 2013:2 kap 8).
_ARCHIVE_SQL = text("""
INSERT INTO public.audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, description)
SELECT :actor, :company, 'RESET_SNAPSHOT', 'journal_entries', je.id, :actor,
       to_jsonb(je) || jsonb_build_object('lines', COALESCE(l.lines, '[]'::jsonb)),
       'Fiscal year reset: full verifikat content archived before deletion (BFL 7 kap)'
  FROM public.journal_entries je
  LEFT JOIN LATERAL (
    SELECT jsonb_agg(jsonb_build_object(
             'account_number',   jel.account_number,
             'debit_amount',     jel.debit_amount,
             'credit_amount',    jel.credit_amount,
             'line_description', jel.line_description,
             'dimensions',       jel.dimensions
           ) ORDER BY jel.sort_order) AS lines
      FROM public.journal_entry_lines jel
     WHERE jel.journal_entry_id = je.id
  ) l ON true
 WHERE je.company_id = :company AND je.fiscal_period_id = :period
""")

_DETACH_SQL = text("""
UPDATE public.document_attachments da
   SET journal_entry_id = NULL, journal_entry_line_id = NULL
 WHERE da.journal_entry_id IN (
         SELECT je.id FROM public.journal_entries je WHERE je.company_id = :company AND je.fiscal_period_id = :period)
    OR da.journal_entry_line_id IN (
         SELECT jel.id FROM public.journal_entry_lines jel JOIN public.journal_entries je ON je.id = jel.journal_entry_id
          WHERE je.company_id = :company AND je.fiscal_period_id = :period)
""")

_CLEANUP_SQL = [
  # Registry lockstep (as undo_sie_import): dimension values and custom dimensions the flipped imports introduced, that
  # no surviving posted/reversed line references. User-created rows (created_by_import_id NULL) are never touched.
  text("""
DELETE FROM public.dimension_values dv
 USING public.dimensions d
 WHERE dv.created_by_import_id = ANY (CAST(:flipped AS uuid[]))
   AND dv.company_id = :company
   AND d.id = dv.dimension_id
   AND NOT EXISTS (
     SELECT 1 FROM public.journal_entries je JOIN public.journal_entry_lines jel ON jel.journal_entry_id = je.id
      WHERE je.company_id = :company AND je.status IN ('posted', 'reversed')
        AND jel.dimensions ->> d.sie_dim_no::text = dv.code)
"""),
  text("""
DELETE FROM public.dimensions d
 WHERE d.created_by_import_id = ANY (CAST(:flipped AS uuid[]))
   AND d.company_id = :company
   AND d.is_system = false
   AND NOT EXISTS (SELECT 1 FROM public.dimension_values dv WHERE dv.dimension_id = d.id)
   AND NOT EXISTS (
     SELECT 1 FROM public.journal_entries je JOIN public.journal_entry_lines jel ON jel.journal_entry_id = je.id
      WHERE je.company_id = :company AND je.status IN ('posted', 'reversed')
        AND jel.dimensions ? d.sie_dim_no::text)
"""),
  # Gap explanations describe a numbering that no longer exists.
  text("DELETE FROM public.voucher_gap_explanations WHERE company_id = :company AND fiscal_period_id = :period"),
  # Each series back to its highest remaining number (0 after a full delete), as undo_sie_import.
  text("""
UPDATE public.voucher_sequences vs
   SET last_number = COALESCE((
         SELECT MAX(je.voucher_number) FROM public.journal_entries je
          WHERE je.company_id = vs.company_id AND je.fiscal_period_id = vs.fiscal_period_id
            AND je.voucher_series = vs.voucher_series AND je.voucher_number > 0), 0),
       updated_at = now()
 WHERE vs.company_id = :company AND vs.fiscal_period_id = :period
"""),
  # The year's IB continuity claim no longer describes anything.
  text("UPDATE public.fiscal_periods SET continuity_verified = NULL, opening_balances_set = false WHERE id = :period AND company_id = :company"),
]


async def _reset_block(session: AsyncSession, company: str, period: str, actor: UUID) -> tuple[int, int]:
  """The function's BEGIN ... EXCEPTION block: (deleted entries, detached documents)."""
  params = {"company": company, "period": period}
  docs_detached = (await session.execute(_DETACH_SQL, params)).rowcount
  # The opening-balance pointer, two-step around enforce_opening_balance_immutability (as undo_sie_import).
  await session.execute(
    text("UPDATE public.fiscal_periods SET opening_balances_set = false WHERE id = :period AND opening_balance_entry_id IS NOT NULL"), params
  )
  await session.execute(
    text("UPDATE public.fiscal_periods SET opening_balance_entry_id = NULL WHERE id = :period AND opening_balance_entry_id IS NOT NULL"), params
  )
  await session.execute(
    text(
      """
      UPDATE public.sie_imports SET opening_balance_entry_id = NULL
       WHERE company_id = :company AND fiscal_period_id = :period AND opening_balance_entry_id IS NOT NULL
      """
    ),
    params,
  )
  await session.execute(_ARCHIVE_SQL, {**params, "actor": str(actor)})
  # Every source_type and status. SET NULL foreign keys unlink; RESTRICT ones (assets, accrual schedules, salary
  # runs) abort the whole block.
  deleted = (
    await session.execute(
      text(
        """
        WITH deleted AS (DELETE FROM public.journal_entries WHERE company_id = :company AND fiscal_period_id = :period RETURNING id)
        SELECT count(*) FROM deleted
        """
      ),
      params,
    )
  ).scalar_one()
  # The year's completed SIE imports have no vouchers left: undone, so the import history says so and the active-hash
  # slot frees for a clean re-import.
  flipped = (
    await session.execute(
      text(
        """
        WITH flipped AS (
          UPDATE public.sie_imports SET status = 'undone', replaced_at = now()
           WHERE company_id = :company AND fiscal_period_id = :period AND status = 'completed' RETURNING id)
        SELECT COALESCE(array_agg(id), '{}') FROM flipped
        """
      ),
      params,
    )
  ).scalar_one()
  for statement in _CLEANUP_SQL:
    await session.execute(statement, {**params, "flipped": [str(f) for f in flipped]})
  return deleted, docs_detached


async def reset_fiscal_year(
  session: AsyncSession, company_id: UUID, period_id: UUID, confirmed_name: str | None, user_id: UUID | None = None
) -> dict[str, Any]:
  """`reset_fiscal_year(p_company_id, p_period_id, p_confirmed_name, p_user_id)`: hard-delete every verifikat of an
  eligible open year, all or nothing (see the module docstring)."""
  actor = await _actor(session, user_id)
  if not await _may_reset(session, company_id, actor):
    return dict(_FORBIDDEN)
  assert actor is not None
  company, period = str(company_id), str(period_id)

  # Serialise concurrent resets / lock-state changes on the same year.
  locked = (
    (
      await session.execute(
        text("SELECT name, period_start, period_end FROM public.fiscal_periods WHERE id = :period AND company_id = :company FOR UPDATE"),
        {"company": company, "period": period},
      )
    )
    .mappings()
    .one_or_none()
  )
  if locked is None:
    return dict(_NOT_FOUND)

  snapshot = await fiscal_year_reset_snapshot(session, company_id, period_id)
  if not snapshot["ok"]:
    return snapshot
  if not snapshot["eligible"]:
    return {"ok": False, "code": "FISCAL_YEAR_RESET_INELIGIBLE", "blockers": snapshot["blockers"]}

  # Typed confirmation: the caller restates the year's label exactly (btrim both sides).
  if confirmed_name is None or confirmed_name.strip(" ") != (locked["name"] or "").strip(" "):
    return {"ok": False, "code": "FISCAL_YEAR_RESET_CONFIRMATION_MISMATCH"}

  try:
    async with session.begin_nested(), sanctioned(session, "gnubok.allow_delete"):
      deleted, docs_detached = await _reset_block(session, company, period, actor)
  except DBAPIError as e:
    code = pg_error_code(e)
    if code == "23503":  # foreign_key_violation: an entry of the year is referenced by another record
      return {"ok": False, "code": "FISCAL_YEAR_RESET_LINKED_ENTRIES"}
    if code == "P0001":  # raise_exception: a protection trigger refused part of the reset
      return {"ok": False, "code": "FISCAL_YEAR_RESET_LINKED_ENTRIES", "detail": pg_error_message(e)}
    raise

  # Behandlingshistorik: the reset as one control action (each deleted entry already fired write_audit_log).
  await session.execute(
    text("""
      INSERT INTO public.audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description)
      VALUES (:actor, :company, 'DELETE', 'journal_entries', :period, :actor,
              jsonb_build_object('fiscal_period_id', CAST(:period AS uuid), 'period_name', CAST(:name AS text),
                                 'period_start', CAST(:start AS date), 'period_end', CAST(:end AS date)),
              jsonb_build_object('deleted_entries', CAST(:deleted AS integer), 'detached_documents', CAST(:docs AS integer)),
              'Fiscal year reset: all verifikationer in the open year hard-deleted on user request; documents detached, never deleted (BFL 7 kap)')
    """),
    {
      "actor": str(actor),
      "company": company,
      "period": period,
      "name": locked["name"],
      "start": locked["period_start"],
      "end": locked["period_end"],
      "deleted": deleted,
      "docs": docs_detached,
    },
  )
  return {"ok": True, "deleted": deleted, "detached_documents": docs_detached, "period_name": locked["name"]}
