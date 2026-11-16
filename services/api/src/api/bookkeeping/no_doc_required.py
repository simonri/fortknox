""" "Inget underlag krävs" (port of src/lib/bookkeeping/no-doc-required.ts, ported early by bookkeeping.api.02 for
the no-document-required, batch and bulk-missing routes).

BFL 5 kap 6 § requires a verifikation for every affärshändelse; where no external underlag exists the verifikation
itself (an egen handling: avskrivning, periodisering, löneberäkning) is the documentation. The flag says exactly that
about one verifikat: it takes the entry off the "saknade underlag" worklist. It writes the sidecar table
journal_entry_no_doc_required only, never the verifikat (which stays immutable); the audit_log trigger records who set
or cleared it. Shared by the dashboard routes, v1 and MCP.
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.service import NEEDS_DOC_SOURCE_TYPES
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_error_message
from api.common.error_messages import get_error_message

CHUNK_SIZE = 500

# Max ids per batch call (the dashboard's selection limit).
NO_DOC_BATCH_MAX = 500

_UPSERT_IGNORE = text("""
  INSERT INTO journal_entry_no_doc_required (journal_entry_id, company_id, user_id, reason)
  SELECT unnest(CAST(:ids AS uuid[])), :c, :u, :r
  ON CONFLICT (journal_entry_id) DO NOTHING
""")


def _failed(error: BaseException) -> OperationOutcome:
  return OperationOutcome(ok=False, code="NO_DOC_REQUIRED_FAILED", message_sv=get_error_message(error))


async def mark_entries_no_doc_required(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, entry_ids: Sequence[str], reason: str | None) -> int:
  """Bulk-mark entries (chunked, idempotent: rows that already exist are left untouched). The caller passes only ids
  of `company_id` that are eligible (posted, document-requiring). Returns the number of ids processed (deduped), not
  the number of new rows. Raises on a failed write."""
  if not entry_ids:
    return 0
  unique_ids = list(dict.fromkeys(entry_ids))
  for i in range(0, len(unique_ids), CHUNK_SIZE):
    chunk = unique_ids[i : i + CHUNK_SIZE]
    try:
      async with session.begin_nested():
        await session.execute(_UPSERT_IGNORE, {"ids": chunk, "c": str(company_id), "u": str(user_id), "r": reason})
    except DBAPIError as e:
      # `throw new Error(error.message)`: the database's own message.
      raise RuntimeError(pg_error_message(e)) from e
  return len(unique_ids)


async def set_no_document_required(ctx: OperationContext, entry_id: str, reason: str | None, *, dry_run: bool = False) -> OperationOutcome:
  try:
    async with ctx.session.begin_nested():
      rows = (
        (
          await ctx.session.execute(
            text("""
              SELECT id, status, voucher_series, voucher_number, source_type FROM journal_entries
               WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
            """),
            {"id": entry_id, "c": ctx.company_id},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    return _failed(e)
  if not rows:
    return OperationOutcome(ok=False, code="JOURNAL_ENTRY_NOT_FOUND")
  entry = rows[0]

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "journal_entry_id": str(entry["id"]),
        "voucher_series": entry["voucher_series"],
        "voucher_number": entry["voucher_number"],
        "status": entry["status"],
        "reason": reason,
        "will": 'mark the verifikat "Inget underlag krävs" (it leaves the missing-underlag worklist); the verifikat itself is not changed',
      },
    )

  try:
    async with ctx.session.begin_nested():
      await ctx.session.execute(
        text("""
          INSERT INTO journal_entry_no_doc_required (journal_entry_id, company_id, user_id, reason) VALUES (CAST(:id AS uuid), :c, :u, :r)
          ON CONFLICT (journal_entry_id) DO UPDATE SET company_id = EXCLUDED.company_id, user_id = EXCLUDED.user_id, reason = EXCLUDED.reason
        """),
        {"id": entry_id, "c": ctx.company_id, "u": ctx.user_id, "r": reason},
      )
  except DBAPIError as e:
    return _failed(e)
  return OperationOutcome(ok=True, data={"journal_entry_id": entry_id, "exempted": True, "reason": reason})


async def clear_no_document_required(ctx: OperationContext, entry_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """Authorization is company-scoped, not user-scoped: any non-viewer member may revoke any exemption in the company
  (a shared bookkeeping artefact); the audit_log trigger captures the actor. Clearing a flag that is not set succeeds
  (idempotent) with removed=false."""
  params = {"id": entry_id, "c": ctx.company_id}
  try:
    async with ctx.session.begin_nested():
      if dry_run:
        found = (
          await ctx.session.execute(
            text("SELECT journal_entry_id FROM journal_entry_no_doc_required WHERE journal_entry_id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"),
            params,
          )
        ).all()
        return OperationOutcome(ok=True, dry_run=True, preview={"journal_entry_id": entry_id, "currently_exempt": bool(found)})
      removed = (
        await ctx.session.execute(
          text(
            "DELETE FROM journal_entry_no_doc_required WHERE journal_entry_id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c RETURNING journal_entry_id"
          ),
          params,
        )
      ).all()
  except DBAPIError as e:
    return _failed(e)
  return OperationOutcome(ok=True, data={"journal_entry_id": entry_id, "exempted": False, "removed": len(removed) > 0})


async def batch_set_no_document_required(ctx: OperationContext, entry_ids: Sequence[str], reason: str | None, *, dry_run: bool = False) -> OperationOutcome:
  """Mark many verifikat. Only POSTED entries of this company whose source type requires an underlag are marked;
  every other id (unknown, other company, draft, reversed, a type that never needs one) is skipped and reported,
  never an error, so one stale id cannot fail a selection."""
  requested = list(dict.fromkeys(entry_ids))
  owned_ids: list[str] = []
  for i in range(0, len(requested), 200):
    chunk = requested[i : i + 200]
    try:
      async with ctx.session.begin_nested():
        rows = await ctx.session.execute(
          text("""
            SELECT id FROM journal_entries
             WHERE company_id = :c AND status = 'posted' AND source_type = ANY(:needs_doc) AND id = ANY(CAST(:ids AS uuid[]))
          """),
          {"c": ctx.company_id, "needs_doc": list(NEEDS_DOC_SOURCE_TYPES), "ids": chunk},
        )
        owned_ids.extend(str(r[0]) for r in rows)
    except DBAPIError as e:
      return _failed(e)
  owned = set(owned_ids)
  skipped = [i for i in requested if i not in owned]

  if dry_run:
    preview: dict[str, Any] = {
      "would_exempt": len(owned_ids),
      "journal_entry_ids": owned_ids,
      "skipped_ids": skipped,
      "reason": reason,
      "will": 'mark the listed posted verifikat "Inget underlag krävs"; the verifikat themselves are not changed',
    }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  if not owned_ids:
    return OperationOutcome(ok=True, data={"exempted": 0, "journal_entry_ids": [], "skipped_ids": skipped})
  try:
    exempted = await mark_entries_no_doc_required(ctx.session, ctx.company_id, ctx.user_id, owned_ids, reason)
  except Exception as err:
    return _failed(err)
  return OperationOutcome(ok=True, data={"exempted": exempted, "journal_entry_ids": owned_ids, "skipped_ids": skipped})
