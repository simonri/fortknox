"""Undoing a register import (port of undoRegisterImport in src/lib/import/register-runs.ts and of the undo_register_import
RPC, Accounted migration 20261004163415).

Deletes the rows the import created that nothing references, puts back the fields it changed on existing rows unless one
changed again or the row has been used since, and reports what it kept and why. A run is undone once."""

import json
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.invoices.sync_draft_vat_headers import ChangedCustomer, sync_draft_vat_headers_for_changed_customers
from api.parties.rows import json_rows

type UndoFailure = Literal["REG_IMPORT_UNDO_NOT_FOUND", "REG_IMPORT_UNDO_ALREADY_UNDONE", "REG_IMPORT_UNDO_FORBIDDEN", "REG_IMPORT_UNDO_FAILED"]

_TABLES = {"customers": "customers", "suppliers": "suppliers", "articles": "articles"}

# Every foreign key pointing at the register table, joined on all of its columns, with the column that says when the
# referring row was last written.
_REFERRERS = """
  SELECT r.relname::text AS referrer, c.conrelid::regclass::text AS referrer_table,
         (SELECT string_agg(format('r.%I = t.%I', ra.attname, ta.attname), ' AND ' ORDER BY k.ord)
            FROM unnest(c.conkey, c.confkey) WITH ORDINALITY AS k(ref_att, tgt_att, ord)
            JOIN pg_attribute ra ON ra.attrelid = c.conrelid AND ra.attnum = k.ref_att
            JOIN pg_attribute ta ON ta.attrelid = c.confrelid AND ta.attnum = k.tgt_att) AS join_cond,
         (SELECT quote_ident(a.attname) FROM pg_attribute a
           WHERE a.attrelid = c.conrelid AND a.attname IN ('updated_at', 'created_at') AND a.attnum > 0 AND NOT a.attisdropped
           ORDER BY a.attname DESC LIMIT 1) AS since_col
    FROM pg_constraint c JOIN pg_class r ON r.oid = c.conrelid
   WHERE c.contype = 'f' AND c.confrelid = CAST(:table AS regclass)
   ORDER BY 1
"""


class _UndoRefused(Exception):
  """What the RPC raised for a run it would not undo."""

  def __init__(self, code: UndoFailure, message: str) -> None:
    super().__init__(message)
    self.code: UndoFailure = code


@dataclass(frozen=True, slots=True)
class UndoOutcome:
  """The report ({deleted, restored, kept}), or the refusal's code. `drafts_not_synced`: restored customers whose open
  drafts the deadline left on the imported VAT header."""

  result: dict[str, Any] | None = None
  code: UndoFailure | None = None
  error: BaseException | None = None
  drafts_not_synced: tuple[str, ...] = ()


async def _references(session: AsyncSession, table: str, ids: list[str], since: Any = None) -> dict[str, set[str]]:
  """The tables whose rows point at each of `ids`; with `since`, counting only rows written after it (any row of a table
  that has no such column)."""
  found: dict[str, set[str]] = {}
  if not ids:
    return found
  for referrer in (await session.execute(text(_REFERRERS), {"table": table})).mappings().all():
    params: dict[str, Any] = {"ids": ids}
    written = ""
    if since is not None and referrer["since_col"]:
      written = f" AND r.{referrer['since_col']} > :since"
      params["since"] = since
    hits = await session.execute(
      text(
        f"SELECT DISTINCT t.id::text FROM {table} t JOIN {referrer['referrer_table']} r ON {referrer['join_cond']} "
        + f"WHERE t.id = ANY(CAST(:ids AS uuid[])){written}"
      ),
      params,
    )
    for row_id in hits.scalars():
      found.setdefault(row_id, set()).add(referrer["referrer"])
  return found


async def _restore(session: AsyncSession, table: str, company_id: str, change: dict[str, Any], used_by: set[str] | None) -> dict[str, Any] | None:
  """Put one updated row's fields back. Answers None when restored, else what the undo kept; {} when there was nothing to
  restore."""
  before, after = change.get("before") or {}, change.get("after") or {}
  columns = (
    (
      await session.execute(
        text("""
        SELECT a.attname::text FROM pg_attribute a
         WHERE a.attrelid = CAST(:table AS regclass) AND a.attname = ANY(CAST(:names AS text[]))
           AND a.attname NOT IN ('id', 'company_id', 'user_id', 'created_at', 'updated_at', 'party_id')
           AND a.attnum > 0 AND NOT a.attisdropped AND a.attgenerated = ''
         ORDER BY a.attname
      """),
        {"table": table, "names": list(before)},
      )
    )
    .scalars()
    .all()
  )
  if not columns:
    return {}
  key = {"id": change["id"], "c": company_id}
  row = "t.id = CAST(:id AS uuid) AND t.company_id = CAST(:c AS uuid)"
  # Compared as jsonb, as the run recorded them.
  current = (
    await session.execute(
      text(f"""
        SELECT t.name, EXISTS (SELECT 1 FROM unnest(CAST(:columns AS text[])) AS k
                                WHERE to_jsonb(t) -> k IS DISTINCT FROM CAST(:after AS jsonb) -> k) AS changed
          FROM {table} t WHERE {row} FOR UPDATE
      """),
      {**key, "columns": columns, "after": json.dumps(after)},
    )
  ).one_or_none()
  if current is None:
    return {}
  kept = {"id": change["id"], "name": current.name}
  if used_by:
    return {**kept, "reason": "used_since_import", "referenced_by": sorted(used_by)}
  if current.changed:
    return {**kept, "reason": "changed_since_import"}
  quoted = [f'"{column}"' for column in columns]
  try:
    async with session.begin_nested():
      await session.execute(
        text(
          f"UPDATE {table} t SET {', '.join(f'{column} = r.{column}' for column in quoted)} "
          + f"FROM jsonb_populate_record(NULL::{table}, CAST(:before AS jsonb)) r WHERE {row}"
        ),
        {**key, "before": json.dumps(before)},
      )
  except IntegrityError:
    # The old value is taken now (a unique number used again since): this one row keeps the imported one.
    return {**kept, "reason": "conflict"}
  return None


async def _audit(session: AsyncSession, run: dict[str, Any], actor: str, action: str, table: str, old: dict[str, Any], new: dict[str, Any], what: str) -> None:
  await session.execute(
    text("""
      INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description)
      VALUES (CAST(:u AS uuid), :c, :action, :table, :run, CAST(:u AS uuid), CAST(:old AS jsonb), CAST(:new AS jsonb), :what)
    """),
    {
      "u": actor,
      "c": run["company_id"],
      "run": run["id"],
      "action": action,
      "table": table,
      "old": json.dumps({"register_import_run_id": str(run["id"]), **old}),
      "new": json.dumps(new),
      "what": f"Register import undone: {what}",
    },
  )


async def undo_register_import_rows(session: AsyncSession, company_id: UUID | str, run_id: UUID | str, actor: UUID | str) -> dict[str, Any]:
  """The undo_register_import RPC, `actor` its p_user_id: any member who may write may undo. Answers {deleted, restored,
  kept}; raises _UndoRefused as the RPC raised."""
  company, user = str(company_id), str(actor)
  writer = await session.execute(
    text("""
      SELECT 1 FROM company_members cm JOIN companies c ON c.id = cm.company_id
       WHERE cm.company_id = CAST(:c AS uuid) AND cm.user_id = CAST(:u AS uuid)
         AND cm.role NOT IN ('viewer', 'invoicer') AND c.archived_at IS NULL
    """),
    {"c": company, "u": user},
  )
  if writer.first() is None:
    raise _UndoRefused("REG_IMPORT_UNDO_FORBIDDEN", f"undo_register_import: no write access to company {company}")

  # A second undo of the same run waits here and then sees it undone.
  found = await session.execute(
    text("SELECT * FROM register_import_runs WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE"), {"id": str(run_id), "c": company}
  )
  locked = found.mappings().one_or_none()
  if locked is None:
    raise _UndoRefused("REG_IMPORT_UNDO_NOT_FOUND", f"undo_register_import: run {run_id} not found")
  run = dict(locked)
  if run["undone_at"] is not None:
    raise _UndoRefused("REG_IMPORT_UNDO_ALREADY_UNDONE", f"undo_register_import: run {run_id} is already undone")
  table = _TABLES[run["kind"]]

  async def lock(ids: list[str]) -> list[str]:
    """The rows that still exist, locked: an invoice about to reference one waits for this transaction."""
    rows = await session.execute(
      text(f"SELECT id::text FROM {table} WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) ORDER BY id FOR UPDATE"),
      {"c": company, "ids": ids},
    )
    return list(rows.scalars())

  present = await lock([str(id_) for id_ in run["created_ids"]])
  referenced = await _references(session, table, present)
  names = await session.execute(
    text(f"SELECT id::text AS id, name FROM {table} WHERE id = ANY(CAST(:ids AS uuid[])) ORDER BY name, id"), {"ids": list(referenced)}
  )
  kept: list[dict[str, Any]] = [{"id": row.id, "name": row.name, "reason": "referenced", "referenced_by": sorted(referenced[row.id])} for row in names]
  removed = await session.execute(
    text(f"DELETE FROM {table} WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) RETURNING id"),
    {"c": company, "ids": [id_ for id_ in present if id_ not in referenced]},
  )
  deleted = len(removed.all())

  changes: list[dict[str, Any]] = run["updated_rows"]
  updated_ids = [change["id"] for change in changes]
  await lock(updated_ids)
  used = await _references(session, table, updated_ids, since=run["created_at"])
  restored = 0
  for change in changes:
    outcome = await _restore(session, table, company, change, used.get(change["id"]))
    if outcome is None:
      restored += 1
    elif outcome:
      kept.append(outcome)

  result = {"deleted": deleted, "restored": restored, "kept": kept}
  await session.execute(
    text("UPDATE register_import_runs SET undone_at = now(), undone_by = CAST(:u AS uuid), undo_result = CAST(:result AS jsonb) WHERE id = :id"),
    {"u": user, "result": json.dumps(result), "id": run["id"]},
  )

  # Behandlingshistorik: customers carry no per-row audit trigger, so these rows are the trace. Counts only.
  created = {"created": len(run["created_ids"])}
  if deleted:
    await _audit(session, run, user, "DELETE", table, created, {"deleted": deleted, "kept": len(kept)}, "created rows nothing references deleted")
  if restored:
    what = "fields the import changed restored on updated rows"
    await _audit(session, run, user, "UPDATE", table, {"updated": len(changes)}, {"restored": restored, "kept": len(kept)}, what)
  if not deleted and not restored:
    await _audit(session, run, user, "UPDATE", "register_import_runs", created, {"deleted": 0, "kept": len(kept)}, "nothing deleted, every row is in use")
  return result


async def undo_register_import(session: AsyncSession, company_id: UUID, run_id: str, user_id: UUID, *, draft_sync_deadline: float | None = None) -> UndoOutcome:
  """undoRegisterImport: undo a run, then move the VAT header of the restored customers' open drafts back with them.
  `draft_sync_deadline` (epoch seconds) bounds that sync only: the run is undone by then either way."""
  looked_up = await attempt(
    session,
    "SELECT undone_at, kind, updated_rows FROM register_import_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": run_id, "c": company_id},
  )
  if looked_up.error is not None:
    return UndoOutcome(code="REG_IMPORT_UNDO_FAILED", error=looked_up.error)
  rows = json_rows(looked_up)
  if not rows:
    return UndoOutcome(code="REG_IMPORT_UNDO_NOT_FOUND")
  [run] = rows
  if run["undone_at"]:
    return UndoOutcome(code="REG_IMPORT_UNDO_ALREADY_UNDONE")

  try:
    async with session.begin_nested():
      result = await undo_register_import_rows(session, company_id, run_id, user_id)
  except _UndoRefused as refused:
    return UndoOutcome(code=refused.code, error=refused)
  except DBAPIError as err:
    return UndoOutcome(code="REG_IMPORT_UNDO_FAILED", error=err)
  if run["kind"] != "customers":
    return UndoOutcome(result=result)

  # A kept row was not restored, so its drafts are left alone.
  kept = {row["id"] for row in result["kept"]}
  changes = [ChangedCustomer(change["id"], change["before"]) for change in run["updated_rows"] or [] if change["id"] not in kept]
  sync = await sync_draft_vat_headers_for_changed_customers(session, company_id, changes, deadline=draft_sync_deadline)
  return UndoOutcome(result=result, drafts_not_synced=tuple(change.id for change in sync.unsynced))
