"""Undo a completed bank file import (ports of src/lib/import/bank-file/undo-operation.ts and undo.ts, and of the
undo_bank_file_import RPC, Accounted migration 20260820071500).

Hard-deletes the import's unbooked transactions, ignored ones included, and marks the import 'undone' so the same file
can be imported again. It never touches booked rows (anchored to a verifikat directly or through a payment or a voucher
link: räkenskapsinformation, unlinked or reversed on their own) nor unbooked rows with payment_match_log history
(append-only, BFL 7 kap); both are reported. Rows stamped with no import id (imported before the stamp existed) are
never matched. Owner/admin only: checked up front, so a dry run is refused too, and again when it writes.
"""

import json
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message, failure
from api.agent import service as operations
from api.bookkeeping.fiscal_year_service import OperationContext
from api.invoices.service import OperationOutcome

_ADMIN_MESSAGE = "Endast ägare eller administratörer kan ångra en bankfilsimport."

_BOOKED = """(
      t.journal_entry_id IS NOT NULL
      OR t.invoice_id IS NOT NULL
      OR t.supplier_invoice_id IS NOT NULL
      OR EXISTS (SELECT 1 FROM invoice_payments ip WHERE ip.transaction_id = t.id)
      OR EXISTS (SELECT 1 FROM supplier_invoice_payments sip WHERE sip.transaction_id = t.id)
      OR EXISTS (SELECT 1 FROM transaction_voucher_links tvl WHERE tvl.transaction_id = t.id)
    )"""
_HAS_MATCH_HISTORY = "EXISTS (SELECT 1 FROM payment_match_log pml WHERE pml.transaction_id = t.id)"
_OF_IMPORT = "t.company_id = CAST(CAST(:c AS text) AS uuid) AND t.bank_file_import_id = CAST(CAST(:i AS text) AS uuid)"


@dataclass(frozen=True, slots=True)
class UndoCounts:
  deletable: int
  booked: int
  match_history: int


class _UndoRefused(Exception):
  """What the RPC raised for an import it would not undo."""


class _UndoForbidden(_UndoRefused):
  """The RPC's 42501: the actor is no owner or admin of the company."""


async def count_undo_effect(session: AsyncSession, company_id: UUID | str, import_id: UUID | str) -> UndoCounts:
  """countUndoEffect: booked rows, unbooked rows with match history, and the rest (what the undo deletes)."""
  row = (
    await session.execute(
      text(f"""
        SELECT count(*) FILTER (WHERE {_BOOKED}) AS booked,
               count(*) FILTER (WHERE NOT {_BOOKED} AND {_HAS_MATCH_HISTORY}) AS match_history,
               count(*) FILTER (WHERE NOT {_BOOKED} AND NOT {_HAS_MATCH_HISTORY}) AS deletable
        FROM transactions t WHERE {_OF_IMPORT}
      """),
      {"c": str(company_id), "i": str(import_id)},
    )
  ).one()
  return UndoCounts(deletable=row.deletable, booked=row.booked, match_history=row.match_history)


async def undo_bank_file_import(session: AsyncSession, company_id: UUID | str, import_id: UUID | str, user_id: UUID | str) -> UndoCounts:
  """The undo_bank_file_import RPC, `user_id` its actor. Raises what the RPC raised."""
  ids = {"c": str(company_id), "i": str(import_id)}
  role = (
    await session.execute(
      text("SELECT role FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid)"), {"c": str(company_id), "u": str(user_id)}
    )
  ).scalar_one_or_none()
  if role not in ("owner", "admin"):
    raise _UndoForbidden("Only company owners and admins can undo bank file imports")

  # The row lock serializes concurrent undos, and an undo with an import of the same file again.
  record = (
    await session.execute(text("SELECT status, filename FROM bank_file_imports WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE"), ids)
  ).one_or_none()
  if record is None:
    raise _UndoRefused(f"Import {import_id} not found")
  if record.status != "completed":
    raise _UndoRefused(f"Import {import_id} is not in completed status (status: {record.status})")

  skipped = await count_undo_effect(session, company_id, import_id)
  deleted = (
    await session.execute(text(f"DELETE FROM transactions t WHERE {_OF_IMPORT} AND NOT {_BOOKED} AND NOT {_HAS_MATCH_HISTORY} RETURNING t.id"), ids)
  ).all()
  counts = UndoCounts(deletable=len(deleted), booked=skipped.booked, match_history=skipped.match_history)

  await session.execute(text("UPDATE bank_file_imports SET status = 'undone' WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)"), ids)
  # Behandlingshistorik: transactions carry no per-row audit trigger, so this row is the trace of what was removed.
  await session.execute(
    text("""
      INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description)
      VALUES (CAST(:u AS uuid), CAST(:c AS uuid), 'DELETE', 'transactions', CAST(:i AS uuid), CAST(:u AS uuid), CAST(:old AS jsonb), CAST(:new AS jsonb),
              'Bank file import undone: batch''s unbooked transactions (ignored included) hard-deleted')
    """),
    {
      **ids,
      "u": str(user_id),
      "old": json.dumps({"bank_file_import_id": str(import_id), "filename": record.filename}),
      "new": json.dumps({"deleted_transactions": counts.deletable, "skipped_booked": counts.booked, "skipped_match_history": counts.match_history}),
    },
  )
  return counts


async def undo_bank_import(
  ctx: OperationContext, import_id: UUID | str | None = None, *, transaction_id: UUID | str | None = None, dry_run: bool = False
) -> OperationOutcome:
  """undoBankImport: the undo as an operation outcome, behind the dashboard, v1 and MCP. The import is named by its id,
  or by one transaction it created. A dry run counts what the undo would delete and skip; it writes nothing."""
  if import_id is None:
    found = await attempt(
      ctx.session,
      "SELECT bank_file_import_id::text AS id FROM transactions WHERE id = CAST(CAST(:t AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)",
      {"t": str(transaction_id), "c": str(ctx.company_id)},
    )
    if found.error is not None:
      return failure("BANK_FILE_UNDO_FAILED", error=found.error)
    import_id = found.first["id"] if found.first else None
    if import_id is None:
      reason = "The transaction did not come from a bank file import." if found.first else "No transaction with this id in the company."
      return failure("BANK_FILE_UNDO_NOT_FOUND", details={"transaction_id": str(transaction_id), "reason": reason})

  record = await attempt(
    ctx.session,
    "SELECT status FROM bank_file_imports WHERE id = CAST(CAST(:i AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)",
    {"i": str(import_id), "c": str(ctx.company_id)},
  )
  if record.error is not None:
    return failure("BANK_FILE_UNDO_FAILED", error=record.error)
  if record.first is None:
    return failure("BANK_FILE_UNDO_NOT_FOUND")

  denied = await operations.require_company_admin(ctx.session, ctx.user_id, ctx.company_id, _ADMIN_MESSAGE)
  if denied is not None:
    return failure("BANK_FILE_UNDO_FORBIDDEN", details=denied.details, message_sv=denied.message_sv)

  status = record.first["status"]
  if status != "completed":
    return failure("BANK_FILE_UNDO_NOT_COMPLETED", details={"status": status})

  if dry_run:
    try:
      async with ctx.session.begin_nested():
        counts = await count_undo_effect(ctx.session, ctx.company_id, import_id)
    except DBAPIError as err:
      return failure("BANK_FILE_UNDO_FAILED", error=err)
    preview: dict[str, Any] = {
      "bank_file_import_id": str(import_id),
      "would_delete_transactions": counts.deletable,
      "skipped_booked": counts.booked,
      "skipped_match_history": counts.match_history,
      "posted_entries_touched": 0,
      "note": "Booked rows and their verifikat are never deleted: unlink or reverse (storno) them separately. "
      + "The import is marked undone so the file can be imported again.",
    }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  try:
    async with ctx.session.begin_nested():
      counts = await undo_bank_file_import(ctx.session, ctx.company_id, import_id, ctx.user_id)
  except _UndoForbidden:
    return failure("BANK_FILE_UNDO_FORBIDDEN")
  except (DBAPIError, _UndoRefused) as err:
    return failure("BANK_FILE_UNDO_FAILED", details={"reason": f"Kunde inte ångra importen: {db_message(err)}"})

  result = {
    "bank_file_import_id": str(import_id),
    "deleted_transactions": counts.deletable,
    "skipped_booked": counts.booked,
    "skipped_match_history": counts.match_history,
  }
  ctx.log.info("bank file import undone", actor=str(ctx.user_id), **result)
  return OperationOutcome(ok=True, data=result)
