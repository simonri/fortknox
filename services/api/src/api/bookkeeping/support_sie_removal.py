"""`support_remove_undone_sie_import` (Accounted migration 20261120140000, crm#1954) as a service: a support operation
removes an undone SIE import and its stornos from the ledger, and gives the replacement import back its old-system
voucher numbers.

The case: a company moving from another system imported a partial SIE file, undid it (one storno per imported
verifikat) and imported the full file. The year reads A1-A400 (the undone import, all reversed), A401-A800 (their
stornos) and A801-A1358 (the full import, whose source_voucher_number is the old system's number). The accountant
wants the books to read as in the old system: A1-A558.

This is Accounted's founder-approved exception (2026-11-20) to Hard Rules 1 and 4, ported on the user's approval of
2026-12-05 (RULINGS 16). Posted verifikat are deleted, and posted verifikat in a locked year are renumbered. It is
narrow in the ways the SQL was:

- Support runs it for one company and one import per call (the `bookkeeping support-remove-undone-sie-import`
  command; Accounted granted EXECUTE to the service role only). It is a dry run unless dry_run is False.
- It acts only on an undone import whose every verifikat is reversed by a posted storno of its own, where the two
  sets net to zero per account and dimension, no other record points at any of them, the year is not closed and
  nothing relying on it was filed or signed (fiscal_year_reset_snapshot's checks). Any miss raises a typed
  SIE_REMOVAL_* error before anything is written.
- It renumbers only when every other verifikat of the series belongs to one completed import of the same year, with
  distinct old-system numbers and no gap explanations yet. Otherwise the freed numbers get gap explanations
  (BFNAR 2013:2).
- The trigger bypasses (retain_sie_batch_entry, enforce_journal_entry_immutability, enforce_period_lock; revision
  0013_support_sie_removal) are honoured only while a transaction-local setting names the import, which this module
  alone sets, through sanctioned(), around the one DELETE and the renumber UPDATEs.
- What is deleted stays in audit_log (the audit triggers write every deleted verifikat and line, and one summary row
  names the file, the counts, the reason and the support actor). The undone sie_imports row is kept and carries the
  receipt in job_result.support_removal. The year's locked_at is left as it is.

Statement for statement the SQL function, run in a savepoint of the caller's transaction (the function was one
statement). Only api.bookkeeping.engine calls it (PLAN 4.3).
"""

import json
from contextlib import suppress
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_reset_rpc import fiscal_year_reset_snapshot
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.db import DBContext, current_db_context, sanctioned, set_session_context

# Blockers of fiscal_year_reset_snapshot that describe this very situation, or that the removal cannot affect because
# the balances do not move: tolerated and reported. Any other blocker, including one added later, refuses.
TOLERATED_BLOCKERS = ("period_locked", "retained_import_history", "sie_import_in_place", "company_lock_date", "next_year_dependency", "cross_year_reference")


class SieRemovalError(RpcError):
  """A RAISE of the function: its message, SQLSTATE and HINT (and DETAIL for SIE_REMOVAL_ENTRIES_REFERENCED)."""

  def __init__(self, message: str, code: str, hint: str | None = None, detail: str | None = None) -> None:
    super().__init__(message, code)
    self.hint = hint
    self.detail = detail


async def _one(session: AsyncSession, sql: str, **params: Any) -> Any:
  return (await session.execute(text(sql), params)).scalar_one_or_none()


async def _row(session: AsyncSession, sql: str, **params: Any) -> Any:
  return (await session.execute(text(sql), params)).mappings().one_or_none()


_BALANCES = """
  SELECT coalesce(jsonb_object_agg(b.account_number, b.net), '{}'::jsonb)
    FROM (
      SELECT l.account_number,
             round(sum(coalesce(l.debit_amount, 0) - coalesce(l.credit_amount, 0)), 2) AS net
        FROM journal_entry_lines l
        JOIN journal_entries e ON e.id = l.journal_entry_id
       WHERE e.company_id = :c
         AND e.fiscal_period_id = :fp
         AND e.status IN ('posted', 'reversed')
       GROUP BY l.account_number
      HAVING round(sum(coalesce(l.debit_amount, 0) - coalesce(l.credit_amount, 0)), 2) <> 0
    ) b
"""

# The replacement import's verifikat of one series (v_batch in the SQL).
_REPLACEMENT = """
  FROM journal_entries j
 WHERE j.company_id = :c AND j.fiscal_period_id = :fp
   AND j.voucher_series = :s AND j.import_batch_id = :b AND j.status <> 'draft'
"""


async def support_remove_undone_sie_import(
  session: AsyncSession, company_id: UUID | str, import_id: UUID | str, reason: str | None, actor_label: str | None, dry_run: bool | None = True
) -> dict[str, Any]:
  """Remove the undone SIE import `import_id` and its stornos from the company's ledger, renumbering the replacement
  import to its old-system numbers (or explaining the freed numbers as a gap). Returns the receipt; raises
  SieRemovalError (SIE_REMOVAL_*) on any precondition miss, RpcError when a statement is refused."""
  try:
    async with session.begin_nested():
      return await _remove(session, company_id, import_id, reason, actor_label, dry_run)
  except DBAPIError as e:
    raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e


async def _remove(
  session: AsyncSession, company_id: UUID | str, import_id: UUID | str, reason: str | None, actor_label: str | None, dry_run: bool | None
) -> dict[str, Any]:
  is_dry_run = True if dry_run is None else dry_run
  v_reason = (reason or "").strip(" ")
  v_actor = (actor_label or "").strip(" ")
  if company_id is None or import_id is None or not 10 <= len(v_reason) <= 1000 or not 2 <= len(v_actor) <= 120:
    raise SieRemovalError(
      "SIE_REMOVAL_INVALID_INPUT: a company, an import, a reason of 10 to 1000 characters and the support actor (2 to 120 characters) are required",
      "22023",
      "invalid_input",
    )
  c, imp = str(company_id), str(import_id)
  v_actor_label = "Support: " + v_actor
  v_today = await _one(session, "SELECT to_char(stockholm_today(), 'YYYY-MM-DD')")

  # The lock every SIE job takes first: no import, undo or repair of this company can run beside this call.
  await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('sie-company:' || CAST(:c AS text), 0))"), {"c": c})

  company = await _row(session, "SELECT archived_at FROM companies WHERE id = :c", c=c)
  if company is None:
    raise SieRemovalError(f"SIE_REMOVAL_NOT_FOUND: company {c} not found", "P0002", "company_not_found")
  if company["archived_at"] is not None or await _one(session, "SELECT 1 FROM company_migration_resets m WHERE m.source_company_id = :c LIMIT 1", c=c):
    raise SieRemovalError("SIE_REMOVAL_COMPANY_ARCHIVED: the company is archived; its records are retained as they are", "55000", "company_archived")

  # 1. Preconditions. Nothing below writes until all of them hold.

  v_import = await _row(session, "SELECT * FROM sie_imports WHERE id = :id AND company_id = :c FOR UPDATE", id=imp, c=c)
  if v_import is None:
    raise SieRemovalError(f"SIE_REMOVAL_NOT_FOUND: SIE import {imp} not found for company {c}", "P0002", "import_not_found")
  if v_import["job_kind"] != "import" or v_import["job_state"] != "undone":
    raise SieRemovalError(
      f"SIE_REMOVAL_IMPORT_NOT_UNDONE: only an undone SIE import can be removed (job_state {v_import['job_state'] or 'none'})", "55000", "import_not_undone"
    )
  job_result = v_import["job_result"]
  if isinstance(job_result, dict) and "support_removal" in job_result:
    removal = job_result["support_removal"]
    removed_at = removal.get("removed_at") if isinstance(removal, dict) else None
    raise SieRemovalError(
      f"SIE_REMOVAL_ALREADY_REMOVED: the import was removed at {'<NULL>' if removed_at is None else _text(removed_at)}", "55000", "already_removed"
    )
  if await _one(
    session,
    "SELECT 1 FROM sie_imports s WHERE s.company_id = :c AND s.job_state IS NOT NULL AND s.job_state NOT IN ('completed', 'undone', 'failed') LIMIT 1",
    c=c,
  ):
    raise SieRemovalError("SIE_REMOVAL_IMPORT_RUNNING: an SIE job of the company has not finished", "55000", "import_running")

  v_period = await _row(session, "SELECT * FROM fiscal_periods WHERE id = :fp AND company_id = :c FOR UPDATE", fp=v_import["fiscal_period_id"], c=c)
  if v_period is None:
    raise SieRemovalError("SIE_REMOVAL_NOT_FOUND: the import has no fiscal year of the company", "P0002", "period_not_found")
  if v_period["is_closed"] or v_period["closed_at"] is not None or v_period["closing_entry_id"] is not None or v_period["closed_externally"]:
    raise SieRemovalError(f'SIE_REMOVAL_PERIOD_CLOSED: the fiscal year "{v_period["name"]}" is closed', "55000", "period_closed")
  if v_period["import_hold"] is not None:
    raise SieRemovalError("SIE_REMOVAL_IMPORT_RUNNING: the fiscal year is held by an SIE job", "55000", "import_running")
  fp = str(v_period["id"])

  # Filed or signed state that relies on the year's verifikat: the year reset's own checks (VAT lock or submit, AGI,
  # ROT/RUT, annual report, bokslut).
  v_reset = await fiscal_year_reset_snapshot(session, c, fp)
  blockers = [b for b in v_reset.get("blockers") or [] if isinstance(b, dict)] if isinstance(v_reset.get("blockers"), list) else []
  # string_agg(DISTINCT code): sorted, and a blocker without a code names nothing.
  refused_codes = sorted({b["code"] for b in blockers if b.get("code") is not None and b["code"] not in TOLERATED_BLOCKERS})
  v_refused = ", ".join(refused_codes) if refused_codes else None
  if v_reset.get("ok") is not True or v_refused is not None:
    raise SieRemovalError(
      f"SIE_REMOVAL_PERIOD_RELIED_UPON: the fiscal year has filed or closing state ({v_refused or v_reset.get('code') or 'unknown'})",
      "55000",
      "period_relied_upon",
    )
  v_tolerated = json.loads(json.dumps(sorted(blockers, key=lambda b: b.get("code") or ""), default=str))

  v_originals = [
    str(r)
    for r in (
      await session.execute(text("SELECT j.id FROM journal_entries j WHERE j.company_id = :c AND j.import_batch_id = :id ORDER BY j.id"), {"c": c, "id": imp})
    ).scalars()
  ]
  if not v_originals:
    raise SieRemovalError("SIE_REMOVAL_NOTHING_TO_REMOVE: the import has no verifikat", "55000", "nothing_to_remove")
  await session.execute(text("SELECT 1 FROM journal_entries j WHERE j.id = ANY (CAST(:ids AS uuid[])) ORDER BY j.id FOR UPDATE"), {"ids": v_originals})

  # Every verifikat of the import is reversed, in the import's year, by a posted storno of its own that nothing has
  # reversed or corrected.
  if await _one(
    session,
    """
    SELECT 1
      FROM journal_entries o
     WHERE o.id = ANY (CAST(:ids AS uuid[]))
       AND (o.status IS DISTINCT FROM 'reversed'
            OR o.fiscal_period_id IS DISTINCT FROM CAST(:fp AS uuid)
            OR NOT EXISTS (
              SELECT 1
                FROM journal_entries s
               WHERE s.id = o.reversed_by_id
                 AND s.company_id = :c
                 AND s.reverses_id = o.id
                 AND s.source_type = 'storno'
                 AND s.status = 'posted'
                 AND s.fiscal_period_id = CAST(:fp AS uuid)
                 AND s.import_batch_id IS NULL
                 AND s.correction_of_id IS NULL
                 AND s.reversed_by_id IS NULL))
     LIMIT 1
    """,
    ids=v_originals,
    fp=fp,
    c=c,
  ):
    raise SieRemovalError(
      "SIE_REMOVAL_NOT_FULLY_REVERSED: every verifikat of the import must be reversed by its own posted storno in the same fiscal year",
      "55000",
      "not_fully_reversed",
    )

  v_stornos = [
    str(r)
    for r in (
      await session.execute(
        text("SELECT o.reversed_by_id FROM journal_entries o WHERE o.id = ANY (CAST(:ids AS uuid[])) ORDER BY o.reversed_by_id"), {"ids": v_originals}
      )
    ).scalars()
  ]
  await session.execute(text("SELECT 1 FROM journal_entries j WHERE j.id = ANY (CAST(:ids AS uuid[])) ORDER BY j.id FOR UPDATE"), {"ids": v_stornos})
  v_removed = v_originals + v_stornos

  v_lines = [
    str(r)
    for r in (
      await session.execute(text("SELECT l.id FROM journal_entry_lines l WHERE l.journal_entry_id = ANY (CAST(:ids AS uuid[]))"), {"ids": v_removed})
    ).scalars()
  ]
  v_line_count = len(v_lines)

  # The two sets cancel out on every account and dimension set, so no balance, report or opening balance of a later
  # year moves.
  if await _one(
    session,
    """
    SELECT 1
      FROM journal_entry_lines l
     WHERE l.journal_entry_id = ANY (CAST(:ids AS uuid[]))
     GROUP BY l.account_number, coalesce(l.dimensions, '{}'::jsonb)
    HAVING round(coalesce(sum(l.debit_amount), 0) - coalesce(sum(l.credit_amount), 0), 2) <> 0
     LIMIT 1
    """,
    ids=v_removed,
  ):
    raise SieRemovalError("SIE_REMOVAL_NOT_NET_ZERO: the import and its stornos do not cancel out on every account", "55000", "not_net_zero")

  # No other record points at any of them, through any foreign key to journal_entries or journal_entry_lines,
  # whatever its delete action. The lines themselves, the set's own storno links and the undone import's own opening
  # balance pointer are expected.
  fks = (
    await session.execute(
      text("""
        SELECT c.conrelid::regclass::text AS tbl, quote_ident(a.attname::text) AS col, a.attname::text AS col_name,
               c.confrelid = 'public.journal_entries'::regclass AS to_entries,
               c.conrelid = c.confrelid AS self_ref,
               c.conrelid = 'public.journal_entry_lines'::regclass AS from_lines,
               c.conrelid = 'public.sie_imports'::regclass AS from_sie_imports
          FROM pg_catalog.pg_constraint c
          CROSS JOIN LATERAL unnest(c.conkey, c.confkey) AS k(src, dst)
          JOIN pg_catalog.pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.src
          JOIN pg_catalog.pg_attribute t ON t.attrelid = c.confrelid AND t.attnum = k.dst
         WHERE c.contype = 'f'
           AND c.confrelid IN ('public.journal_entries'::regclass, 'public.journal_entry_lines'::regclass)
           AND t.attname = 'id'
         ORDER BY c.conrelid::regclass::text, a.attname
      """)
    )
  ).mappings()
  v_refs: list[dict[str, Any]] = []
  for fk in list(fks):
    if fk["from_lines"] and fk["to_entries"]:
      continue
    extra = ""
    if fk["self_ref"]:
      extra = " AND NOT (r.id = ANY (CAST(:ids AS uuid[])))"
    elif fk["from_sie_imports"] and fk["col_name"] == "opening_balance_entry_id":
      extra = " AND r.id <> CAST(:imp AS uuid)"
    count = await _one(
      session,
      f"SELECT count(*) FROM {fk['tbl']} r WHERE r.{fk['col']} = ANY (CAST(:ids AS uuid[])){extra}",
      ids=v_removed if fk["to_entries"] else v_lines,
      imp=imp,
    )
    if count > 0:
      # In jsonb's key order (by length), so DETAIL reads as v_refs::text did.
      v_refs.append({"rows": count, "table": fk["tbl"], "column": fk["col_name"]})
  if v_refs:
    listed = ", ".join(f"{r['table']}.{r['column']} ({r['rows']})" for r in v_refs)
    raise SieRemovalError(
      f"SIE_REMOVAL_ENTRIES_REFERENCED: other records point at the verifikat to remove: {listed}",
      "55000",
      "entries_referenced",
      json.dumps(v_refs, separators=(", ", ": ")),
    )

  # The source system's correction history of the removed verifikat (no foreign key): kept, and counted.
  v_rattelse_rows = await _one(
    session,
    "SELECT count(*)::integer FROM journal_entry_rattelse_log r WHERE r.company_id = :c AND r.journal_entry_id = ANY (CAST(:ids AS uuid[]))",
    c=c,
    ids=v_removed,
  )

  v_balance_before = await _one(session, f"SELECT ({_BALANCES})::text", c=c, fp=fp)

  # The plan per series: renumber the replacement to the old system's numbers, or explain the freed numbers as a gap.
  v_plans: list[dict[str, Any]] = []
  series_list = (
    await session.execute(
      text("SELECT DISTINCT j.voucher_series FROM journal_entries j WHERE j.id = ANY (CAST(:ids AS uuid[])) ORDER BY 1"), {"ids": v_removed}
    )
  ).scalars()
  for v_series in list(series_list):
    v_plans.append(await _plan(session, c, fp, imp, v_series, v_removed))

  v_receipt: dict[str, Any] = {
    "ok": True,
    "dry_run": is_dry_run,
    "company_id": c,
    "import_id": imp,
    "filename": v_import["filename"],
    "fiscal_period": await _one(
      session,
      """SELECT jsonb_build_object('id', p.id, 'name', p.name, 'start', p.period_start, 'end', p.period_end, 'locked_at', p.locked_at)
           FROM fiscal_periods p WHERE p.id = :fp""",
      fp=fp,
    ),
    "removed": {"imported_verifikat": len(v_originals), "stornos": len(v_stornos), "verifikat": len(v_removed), "lines": v_line_count},
    "series": v_plans,
    "retained_rattelse_log_rows": v_rattelse_rows,
    "tolerated_year_state": v_tolerated,
    "reason": v_reason,
    "actor_label": v_actor_label,
    "removed_at": None,
  }

  if is_dry_run:
    return v_receipt

  # 2. Delete the stornos and the undone import's verifikat. One statement, so the storno links inside the set never
  # fire their ON DELETE SET NULL as an UPDATE of a posted verifikat; the lines cascade. The audit triggers write
  # every deleted verifikat and line, as the support actor.
  previous = current_db_context(session) or DBContext()
  await set_session_context(session, DBContext(company_id=previous.company_id, actor_type="system", actor_label=v_actor_label))
  try:
    await session.execute(
      text("UPDATE sie_imports SET opening_balance_entry_id = NULL WHERE id = :id AND opening_balance_entry_id = ANY (CAST(:ids AS uuid[]))"),
      {"id": imp, "ids": v_removed},
    )

    async with sanctioned(session, "gnubok.allow_delete", support_sie_removal=UUID(imp)):
      deleted = (
        await session.execute(text("DELETE FROM journal_entries j WHERE j.company_id = :c AND j.id = ANY (CAST(:ids AS uuid[]))"), {"c": c, "ids": v_removed})
      ).rowcount  # type: ignore[attr-defined]
    if deleted != len(v_removed):
      raise SieRemovalError(f"SIE_REMOVAL_INCOMPLETE: {deleted} of {len(v_removed)} verifikat deleted", "P0001", "incomplete")

    # 3. Renumber, or explain the gap, per series.
    for v_plan in v_plans:
      await _apply(session, c, fp, v_import, v_plan, v_reason, v_today)

    # Defense in depth: the year's balances are what they were.
    if await _one(session, f"SELECT ({_BALANCES}) IS DISTINCT FROM CAST(:before AS jsonb)", c=c, fp=fp, before=v_balance_before):
      raise SieRemovalError("SIE_REMOVAL_BALANCE_CHANGED: the fiscal year's account balances would change", "P0001", "balance_changed")

    # 4. Record it.
    v_receipt["removed_at"] = await _one(session, "SELECT to_jsonb(clock_timestamp())")

    # The undone import stays in the history, now marked removed with its receipt (the import history and the
    # behandlingshistorik read it).
    receipt_json = json.dumps(v_receipt)
    await session.execute(
      text("""
        UPDATE sie_imports
           SET job_result = CASE WHEN jsonb_typeof(job_result) = 'object' THEN job_result ELSE '{}'::jsonb END
                            || jsonb_build_object('support_removal', CAST(:receipt AS jsonb))
         WHERE id = :id
      """),
      {"receipt": receipt_json, "id": imp},
    )

    shown = v_import["filename"] if v_import["filename"] is not None else imp
    description = (
      f"Support removed the undone SIE import {shown} from the ledger: {len(v_originals)} imported verifikat and "
      + f"{len(v_stornos)} stornos deleted (support_remove_undone_sie_import). Reason: {v_reason}"
    )
    await session.execute(
      text("""
        INSERT INTO audit_log (
          user_id, company_id, action, table_name, record_id, actor_id,
          old_state, new_state, description, actor_type, actor_label
        ) VALUES (
          :u, :c, 'UPDATE', 'sie_imports', :id, NULL,
          jsonb_build_object(
            'removed_verifikat_ids', to_jsonb(CAST(:originals AS uuid[])),
            'removed_storno_ids', to_jsonb(CAST(:stornos AS uuid[])),
            'account_balances', CAST(:before AS jsonb)),
          CAST(:receipt AS jsonb),
          left(:description, 2000),
          'system',
          :label
        )
      """),
      {
        "u": v_import["user_id"],
        "c": c,
        "id": imp,
        "originals": v_originals,
        "stornos": v_stornos,
        "before": v_balance_before,
        "receipt": receipt_json,
        "description": description,
        "label": v_actor_label,
      },
    )
  except BaseException:
    # A refused statement has aborted the savepoint, whose rollback restores app.*; the caller needs the refusal's
    # own message, not the reset's (as sanctioned() does). set_session_context sets session.info before it executes.
    with suppress(Exception):
      await set_session_context(session, previous)
    raise
  await set_session_context(session, previous)

  return v_receipt


def _text(value: Any) -> str:
  """A jsonb value read with ->> (a string as is, anything else as its JSON text)."""
  return value if isinstance(value, str) else json.dumps(value)


async def _plan(session: AsyncSession, c: str, fp: str, imp: str, v_series: str, v_removed: list[str]) -> dict[str, Any]:
  v_why: str | None = None
  v_rep_filename: str | None = None
  v_from: dict[str, Any] | None = None
  v_to: dict[str, Any] | None = None
  v_renumbered = 0
  v_gaps: list[dict[str, int]] = []

  v_last_before = await _one(
    session,
    "SELECT vs.last_number FROM voucher_sequences vs WHERE vs.company_id = :c AND vs.fiscal_period_id = :fp AND vs.voucher_series = :s FOR UPDATE",
    c=c,
    fp=fp,
    s=v_series,
  )

  v_removed_ranges = await _one(
    session,
    """
    SELECT coalesce(jsonb_agg(jsonb_build_object('from', r.lo, 'to', r.hi) ORDER BY r.lo), '[]'::jsonb)
      FROM (
        SELECT min(x.n) AS lo, max(x.n) AS hi
          FROM (
            SELECT j.voucher_number AS n,
                   j.voucher_number - row_number() OVER (ORDER BY j.voucher_number) AS grp
              FROM journal_entries j
             WHERE j.id = ANY (CAST(:ids AS uuid[]))
               AND j.voucher_series = :s
          ) x
         GROUP BY x.grp
      ) r
    """,
    ids=v_removed,
    s=v_series,
  )

  # What stays in the series once the set is gone.
  stays = await _row(
    session,
    """
    SELECT count(*)::integer AS remaining,
           count(DISTINCT j.import_batch_id)::integer
             + CASE WHEN bool_or(j.import_batch_id IS NULL) THEN 1 ELSE 0 END AS batch_count,
           CAST(min(j.import_batch_id::text) AS uuid) AS batch
      FROM journal_entries j
     WHERE j.company_id = :c
       AND j.fiscal_period_id = :fp
       AND j.voucher_series = :s
       AND j.status <> 'draft'
       AND NOT (j.id = ANY (CAST(:ids AS uuid[])))
    """,
    c=c,
    fp=fp,
    s=v_series,
    ids=v_removed,
  )
  v_remaining, v_batch_count = stays["remaining"], stays["batch_count"]
  v_batch = str(stays["batch"]) if stays["batch"] is not None else None
  params = {"c": c, "fp": fp, "s": v_series, "b": v_batch}

  if v_remaining > 0:
    if v_batch_count != 1 or v_batch is None:
      v_why = "other_verifikat_in_series"
    else:
      rep = await _row(
        session, "SELECT s.id, s.filename, s.job_kind, s.job_state, s.fiscal_period_id FROM sie_imports s WHERE s.id = :b AND s.company_id = :c", b=v_batch, c=c
      )
      if rep is not None:
        v_rep_filename = rep["filename"]
      if rep is None or rep["job_kind"] != "import" or rep["job_state"] != "completed" or str(rep["fiscal_period_id"]) != fp:
        v_why = "replacement_is_not_a_completed_import_of_the_year"
      elif await _one(
        session, f"SELECT 1 {_REPLACEMENT} AND (j.status <> 'posted' OR j.source_voucher_number IS NULL OR j.source_voucher_number <= 0) LIMIT 1", **params
      ):
        v_why = "replacement_lacks_source_numbers"
      elif await _one(session, f"SELECT 1 {_REPLACEMENT} GROUP BY j.source_voucher_number HAVING count(*) > 1 LIMIT 1", **params):
        v_why = "replacement_source_numbers_repeat"
      elif await _one(session, f"SELECT count(*) FROM (SELECT DISTINCT j.source_voucher_series {_REPLACEMENT}) d", **params) != 1:
        v_why = "replacement_spans_several_source_series"
  if v_why is None and await _one(
    session,
    "SELECT 1 FROM voucher_gap_explanations g WHERE g.company_id = :c AND g.fiscal_period_id = :fp AND g.voucher_series = :s LIMIT 1",
    c=c,
    fp=fp,
    s=v_series,
  ):
    v_why = "series_has_gap_explanations"

  if v_why is None:
    # Renumber: each verifikat of the replacement takes its old-system number; the counter continues after the
    # highest kept number; a gap in the old system's own series gets an explanation.
    if v_remaining > 0:
      span = await _row(
        session,
        f"""
        SELECT jsonb_build_object('from', min(j.voucher_number), 'to', max(j.voucher_number)) AS from_,
               jsonb_build_object('from', min(j.source_voucher_number), 'to', max(j.source_voucher_number)) AS to_,
               (count(*) FILTER (WHERE j.voucher_number <> j.source_voucher_number))::integer AS renumbered,
               max(j.source_voucher_number) AS last_after
        {_REPLACEMENT}
        """,
        **params,
      )
      v_from, v_to, v_renumbered, v_last_after = span["from_"], span["to_"], span["renumbered"], span["last_after"]
      v_gaps = await _one(
        session,
        f"""
        SELECT coalesce(jsonb_agg(jsonb_build_object('gap_start', x.n + 1, 'gap_end', x.nxt - 1) ORDER BY x.n), '[]'::jsonb)
          FROM (
            SELECT u.n, lead(u.n) OVER (ORDER BY u.n) AS nxt
              FROM (
                SELECT 0 AS n
                UNION ALL
                SELECT j.source_voucher_number {_REPLACEMENT}
              ) u
          ) x
         WHERE x.nxt > x.n + 1
        """,
        **params,
      )
    else:
      # Nothing else in the series: it starts over.
      v_last_after = 0
      v_batch = None
  else:
    # Explain the freed numbers: every gap the removal leaves (between the kept numbers, from 1, and up to the
    # counter) that holds one of them.
    v_last_after = v_last_before
    v_batch = None
    v_gaps = await _one(
      session,
      """
      WITH kept AS (
        SELECT j.voucher_number AS n
          FROM journal_entries j
         WHERE j.company_id = :c AND j.fiscal_period_id = :fp
           AND j.voucher_series = :s AND j.status <> 'draft'
           AND NOT (j.id = ANY (CAST(:ids AS uuid[])))
      ), bounds AS (
        SELECT u.n, lead(u.n) OVER (ORDER BY u.n) AS nxt
          FROM (SELECT 0 AS n UNION ALL SELECT kept.n FROM kept) u
      ), gaps AS (
        SELECT b.n + 1 AS gap_start, b.nxt - 1 AS gap_end FROM bounds b WHERE b.nxt > b.n + 1
        UNION ALL
        SELECT max(u.n) + 1, coalesce(CAST(:last_before AS integer), 0)
          FROM (SELECT 0 AS n UNION ALL SELECT kept.n FROM kept) u
        HAVING coalesce(CAST(:last_before AS integer), 0) > max(u.n)
      )
      SELECT coalesce(jsonb_agg(jsonb_build_object('gap_start', g.gap_start, 'gap_end', g.gap_end) ORDER BY g.gap_start), '[]'::jsonb)
        FROM gaps g
       WHERE EXISTS (
         SELECT 1 FROM journal_entries r
          WHERE r.id = ANY (CAST(:ids AS uuid[]))
            AND r.voucher_series = :s
            AND r.voucher_number BETWEEN g.gap_start AND g.gap_end)
      """,
      c=c,
      fp=fp,
      s=v_series,
      ids=v_removed,
      last_before=v_last_before,
    )

  return {
    "series": v_series,
    "mode": "renumber" if v_why is None else "gap_explanations",
    "not_renumbered_because": v_why,
    "removed_numbers": v_removed_ranges,
    "replacement_import_id": v_batch,
    "replacement_filename": v_rep_filename if v_batch is not None else None,
    "renumbered": v_renumbered,
    "renumbered_from": v_from,
    "renumbered_to": v_to,
    "last_number_before": v_last_before,
    "last_number_after": v_last_after,
    "gap_explanations": v_gaps,
  }


async def _apply(session: AsyncSession, c: str, fp: str, v_import: Any, v_plan: dict[str, Any], v_reason: str, v_today: str) -> None:
  v_series = v_plan["series"]
  if v_plan["mode"] == "renumber":
    v_batch = v_plan["replacement_import_id"]
    if v_batch is not None and v_plan["renumbered"] > 0:
      params = {"c": c, "fp": fp, "s": v_series, "b": v_batch}
      async with sanctioned(session, support_sie_renumber=UUID(v_batch)):
        # uq_journal_entries_voucher_number is checked row by row: when a target number is still held by another
        # verifikat of the series, move the ones that change above every number first.
        if await _one(
          session,
          """
          SELECT 1
            FROM journal_entries a
            JOIN journal_entries b
              ON b.company_id = a.company_id
             AND b.fiscal_period_id = a.fiscal_period_id
             AND b.voucher_series = a.voucher_series
             AND b.voucher_number = a.source_voucher_number
             AND b.id <> a.id
           WHERE a.company_id = :c AND a.fiscal_period_id = :fp
             AND a.voucher_series = :s AND a.import_batch_id = :b
             AND a.voucher_number <> a.source_voucher_number
           LIMIT 1
          """,
          **params,
        ):
          v_offset = await _one(
            session,
            """SELECT greatest(max(j.voucher_number), max(j.source_voucher_number)) FROM journal_entries j
                WHERE j.company_id = :c AND j.fiscal_period_id = :fp AND j.voucher_series = :s""",
            c=c,
            fp=fp,
            s=v_series,
          )
          await session.execute(
            text("""
              UPDATE journal_entries j
                 SET voucher_number = j.voucher_number + :offset
               WHERE j.company_id = :c AND j.fiscal_period_id = :fp
                 AND j.voucher_series = :s AND j.import_batch_id = :b
                 AND j.status = 'posted'
                 AND j.voucher_number <> j.source_voucher_number
            """),
            {**params, "offset": v_offset},
          )
        await session.execute(
          text("""
            UPDATE journal_entries j
               SET voucher_number = j.source_voucher_number
             WHERE j.company_id = :c AND j.fiscal_period_id = :fp
               AND j.voucher_series = :s AND j.import_batch_id = :b
               AND j.status = 'posted'
               AND j.voucher_number <> j.source_voucher_number
          """),
          params,
        )

      if await _one(
        session,
        f"SELECT 1 {_REPLACEMENT} AND j.voucher_number IS DISTINCT FROM j.source_voucher_number LIMIT 1",
        **params,
      ):
        raise SieRemovalError(f"SIE_REMOVAL_INCOMPLETE: series {v_series} was not fully renumbered", "P0001", "incomplete")

    await session.execute(
      text("""
        INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number)
        VALUES (:c, :u, :fp, :s, :last)
        ON CONFLICT (company_id, fiscal_period_id, voucher_series)
        DO UPDATE SET last_number = EXCLUDED.last_number, updated_at = now()
      """),
      {"c": c, "u": v_import["user_id"], "fp": fp, "s": v_series, "last": v_plan["last_number_after"]},
    )

    v_text = (
      f"Numret finns inte i det tidigare systemets verifikationsserie: SIE-filen {v_plan['replacement_filename'] or ''} har inget "
      + f"verifikat med numret. Serien följer det systemets numrering sedan support tog bort en ångrad import {v_today}."
    )
  else:
    shown = v_import["filename"] if v_import["filename"] is not None else str(v_import["id"])
    v_text = f"Numren användes av den ångrade SIE-importen {shown} och dess vändningsverifikationer, som support tog bort {v_today}. Skäl: {v_reason}"

  await session.execute(
    text("""
      INSERT INTO voucher_gap_explanations
        (company_id, user_id, fiscal_period_id, voucher_series, gap_start, gap_end, explanation)
      SELECT :c, :u, :fp, :s, CAST(g ->> 'gap_start' AS integer), CAST(g ->> 'gap_end' AS integer), left(:explanation, 500)
        FROM jsonb_array_elements(CAST(:gaps AS jsonb)) g
      ON CONFLICT (company_id, fiscal_period_id, voucher_series, gap_start, gap_end) DO NOTHING
    """),
    {"c": c, "u": v_import["user_id"], "fp": fp, "s": v_series, "explanation": v_text, "gaps": json.dumps(v_plan["gap_explanations"])},
  )
