"""Verifikat that "Radera verifikat" (delete_last_voucher) can never delete, whoever asks (port of
src/lib/core/bookkeeping/voucher-delete-guard.ts, bookkeeping.api.17, ported early by bookkeeping.delta.03; PH 212,
crm#1438). Two database triggers refuse them:

- an SIE-imported verifikat (import_batch_id set): retain_sie_batch_entry refuses the DELETE with 55000. It leaves
  the ledger only with its whole import, by the import's batch storno;
- the storno of a verifikat whose SIE import is undoing, undone or replaced: retain_sie_undo_reversal refuses the
  flip of the original back to 'posted' that delete_last_voucher makes, with P0001. Deleting it would make the import
  active again while the import says undone.

The predicates below are the triggers' own, read before the RPC, so the voucher page does not offer the action and
the DELETE route answers a typed 409 that names the way out instead of logging a failed RPC. The triggers stay the
authority: a read that fails here lets the RPC decide.
"""

import re
from collections.abc import Mapping
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

type SieDeleteBlock = Literal["sie_batch_entry", "sie_undo_storno"]

SIE_DELETE_BLOCK_CODE: dict[str, str] = {
  "sie_batch_entry": "JOURNAL_ENTRY_DELETE_SIE_BATCH_ENTRY",
  "sie_undo_storno": "JOURNAL_ENTRY_DELETE_SIE_UNDO_STORNO",
}
"""Structured registry code the DELETE route answers for each block."""

_UNREAD = object()


async def _maybe_single(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """`.maybeSingle()` whose error the TS ignored: a failed read answers no row, and the trigger decides."""
  try:
    async with session.begin_nested():
      row = (await session.execute(text(sql), params)).mappings().one_or_none()
  except DBAPIError:
    return None
  return dict(row) if row is not None else None


def is_undone_sie_import(row: Mapping[str, Any]) -> bool:
  """retain_sie_undo_reversal's import condition."""
  return row.get("job_state") in ("undoing", "undone") or row.get("status") in ("undone", "replaced")


async def read_sie_delete_block(
  session: AsyncSession, company_id: UUID | str, entry: Mapping[str, Any], original: Mapping[str, Any] | None | object = _UNREAD
) -> SieDeleteBlock | None:
  """Which trigger would refuse deleting this verifikat, or None. `original` is the verifikat the entry reverses when
  the caller already holds it (the chain route does; None when it found none); otherwise it is read here. Only a
  storno of an SIE verifikat costs a second read (its import's state)."""
  if entry.get("import_batch_id"):
    return "sie_batch_entry"
  if not entry.get("reverses_id"):
    return None

  reversed_entry: Mapping[str, Any] | None
  if original is _UNREAD:
    reversed_entry = await _maybe_single(
      session,
      "SELECT import_batch_id, status FROM journal_entries WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
      {"id": str(entry["reverses_id"]), "c": company_id},
    )
  else:
    reversed_entry = original if isinstance(original, Mapping) else None
  # The trigger fires only on the flip from 'reversed' back to 'posted'.
  if not reversed_entry or not reversed_entry.get("import_batch_id") or reversed_entry.get("status") != "reversed":
    return None

  sie_import = await _maybe_single(
    session,
    "SELECT job_state, status FROM sie_imports WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": str(reversed_entry["import_batch_id"]), "c": company_id},
  )
  return "sie_undo_storno" if sie_import is not None and is_undone_sie_import(sie_import) else None


_BATCH_ENTRY = re.compile(r"SIE batch entries cannot be deleted", re.IGNORECASE)
_UNDO_STORNO = re.compile(r"undone SIE import cannot be restored", re.IGNORECASE)


def sie_delete_block_from_db_error(error: Any) -> SieDeleteBlock | None:
  """The same refusals as the database raised them: the backstop when the state changed between the read above and
  the RPC (an undo that started in between). `error` carries the database `message`, as the supabase error did."""
  message = error.get("message") if isinstance(error, Mapping) else getattr(error, "message", None)
  if not isinstance(message, str):
    message = ""
  if _BATCH_ENTRY.search(message):
    return "sie_batch_entry"
  if _UNDO_STORNO.search(message):
    return "sie_undo_storno"
  return None
