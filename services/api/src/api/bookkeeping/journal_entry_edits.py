"""Edits that never touch a posted verifikat's bookkeeping fields (port of
src/lib/core/bookkeeping/journal-entry-edits.ts, in part: updateDraftJournalEntry's write path, normalizeNote and
setJournalEntryNote, ported early by bookkeeping.api.02 for the draft PATCH and the notes route; previewDraftUpdate,
the dry run the v1 operation uses, stays with bookkeeping.api.09):

- editing a DRAFT in place (header and lines) through the engine's update_draft_entry, which refuses anything but a
  draft (a posted entry is corrected with storno or inline rättelse, never edited);
- the internal note (anteckning), annotation metadata the journal_entries immutability trigger allows on posted
  entries too.
"""

from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from api.bookkeeping import engine
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.service import is_bookkeeping_error
from api.common.error_messages import get_error_message


def _typed_failure(err: BaseException) -> OperationOutcome:
  return OperationOutcome(ok=False, code=getattr(err, "code", None), error=err)


async def update_draft_journal_entry(ctx: OperationContext, entry_id: str, input_: dict[str, Any]) -> OperationOutcome:
  try:
    entry = await engine.update_draft_entry(ctx.session, ctx.company_id, ctx.user_id, entry_id, input_)
  except Exception as err:
    if is_bookkeeping_error(err):
      return _typed_failure(err)
    # Untyped errors map to Swedish: the raw message is logged and never reaches the user verbatim (#337).
    ctx.log.error("failed to update draft journal entry", error=repr(err), entryId=entry_id)  # noqa: TRY400 - the TS log.error
    return OperationOutcome(ok=False, code="JOURNAL_ENTRY_UPDATE_FAILED", message_sv=get_error_message(err, context="journal_entry"))
  return OperationOutcome(ok=True, data=entry)


def normalize_note(notes: str | None) -> str | None:
  """Whitespace-only clears the note, as the MCP set_voucher_note commit does."""
  return notes if isinstance(notes, str) and notes.strip() != "" else None


async def set_journal_entry_note(ctx: OperationContext, entry_id: str, raw_notes: str | None, *, dry_run: bool = False) -> OperationOutcome:
  notes = normalize_note(raw_notes)
  params = {"id": entry_id, "c": ctx.company_id}
  if dry_run:
    try:
      async with ctx.session.begin_nested():
        rows = (
          (
            await ctx.session.execute(
              text(
                "SELECT id, voucher_series, voucher_number, status, notes FROM journal_entries WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"
              ),
              params,
            )
          )
          .mappings()
          .all()
        )
    except DBAPIError as e:
      return OperationOutcome(ok=False, code="JOURNAL_ENTRY_NOTE_FAILED", message_sv=get_error_message(e))
    if not rows:
      return OperationOutcome(ok=False, code="JOURNAL_ENTRY_NOT_FOUND")
    entry = rows[0]
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "journal_entry_id": str(entry["id"]),
        "voucher_series": entry["voucher_series"],
        "voucher_number": entry["voucher_number"],
        "status": entry["status"],
        "old_notes": entry["notes"],
        "new_notes": notes,
      },
    )

  # Notes-only UPDATE: the journal_entries immutability trigger allows exactly this on committed entries.
  try:
    async with ctx.session.begin_nested():
      rows = (
        (
          await ctx.session.execute(
            text("""
              UPDATE journal_entries SET notes = :notes WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
              RETURNING id, voucher_series, voucher_number
            """),
            {**params, "notes": notes},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    return OperationOutcome(ok=False, code="JOURNAL_ENTRY_NOTE_FAILED", message_sv=get_error_message(e))
  # Zero rows = the entry doesn't exist in this company: report it instead of a phantom success.
  if not rows:
    return OperationOutcome(ok=False, code="JOURNAL_ENTRY_NOT_FOUND")
  data = rows[0]
  return OperationOutcome(
    ok=True,
    data={"journal_entry_id": str(data["id"]), "voucher_series": data["voucher_series"], "voucher_number": data["voucher_number"], "notes": notes},
  )
