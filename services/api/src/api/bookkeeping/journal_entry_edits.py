"""Edits that never touch a posted verifikat's bookkeeping fields (port of
src/lib/core/bookkeeping/journal-entry-edits.ts: updateDraftJournalEntry's write path, normalizeNote and
setJournalEntryNote, ported early by bookkeeping.api.02 for the draft PATCH and the notes route; previewDraftUpdate,
the dry run the v1 operation uses, by bookkeeping.api.09):

- editing a DRAFT in place (header and lines) through the engine's update_draft_entry, which refuses anything but a
  draft (a posted entry is corrected with storno or inline rättelse, never edited);
- the internal note (anteckning), annotation metadata the journal_entries immutability trigger allows on posted
  entries too.
"""

from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from api.accounts import service as ledger
from api.bookkeeping import engine
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import (
  AccountsNotInChartError,
  CannotEditNonDraftError,
  EntryDateOutsideFiscalPeriodError,
  FiscalPeriodNotFoundError,
  JournalEntryNotBalancedError,
  JournalEntryNotFoundError,
  is_bookkeeping_error,
)
from api.common.error_messages import get_error_message
from api.public_v1 import service as public_v1


def _typed_failure(err: BaseException) -> OperationOutcome:
  return OperationOutcome(ok=False, code=getattr(err, "code", None), error=err)


async def update_draft_journal_entry(ctx: OperationContext, entry_id: str, input_: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  if dry_run:
    return await _preview_draft_update(ctx, entry_id, input_)
  try:
    entry = await engine.update_draft_entry(ctx.session, ctx.company_id, ctx.user_id, entry_id, input_)
  except Exception as err:
    if is_bookkeeping_error(err):
      return _typed_failure(err)
    # Untyped errors map to Swedish: the raw message is logged and never reaches the user verbatim (#337).
    ctx.log.error("failed to update draft journal entry", error=repr(err), entryId=entry_id)  # noqa: TRY400 - the TS log.error
    return OperationOutcome(ok=False, code="JOURNAL_ENTRY_UPDATE_FAILED", message_sv=get_error_message(err, context="journal_entry"))
  return OperationOutcome(ok=True, data=entry)


async def _first_row(ctx: OperationContext, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """`.maybeSingle()` whose error the TS ignored: a failed read is no row."""
  try:
    async with ctx.session.begin_nested():
      row = (await ctx.session.execute(text(sql), params)).mappings().first()
  except DBAPIError:
    return None
  return pg_row(row) if row is not None else None


async def _preview_draft_update(ctx: OperationContext, entry_id: str, input_: dict[str, Any]) -> OperationOutcome:
  """previewDraftUpdate: the dry run reads and validates only (no header update, no line replacement, no account
  backfill) and answers what the edit would write."""
  existing = await _first_row(
    ctx,
    "SELECT id, status, voucher_series FROM journal_entries WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": entry_id, "c": ctx.company_id},
  )
  if existing is None:
    return _typed_failure(JournalEntryNotFoundError())
  if existing["status"] != "draft":
    return _typed_failure(CannotEditNonDraftError(existing["status"]))

  lines = input_["lines"]
  try:
    engine.assert_lines_well_formed(lines)
  except Exception as err:
    if not is_bookkeeping_error(err):
      raise
    return _typed_failure(err)
  valid, total_debit, total_credit = engine.validate_balance(lines)
  if not valid:
    return _typed_failure(JournalEntryNotBalancedError(total_debit, total_credit, "draft"))

  period = await _first_row(
    ctx,
    "SELECT name, period_start, period_end FROM fiscal_periods WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": input_.get("fiscal_period_id"), "c": ctx.company_id},
  )
  if period is None:
    return _typed_failure(FiscalPeriodNotFoundError())
  entry_date = input_["entry_date"]
  if entry_date < period["period_start"] or entry_date > period["period_end"]:
    return _typed_failure(EntryDateOutsideFiscalPeriodError(entry_date, period["name"], period["period_start"], period["period_end"]))

  # The header update is refused by the lock triggers in a locked/closed period or behind the company lock date: the
  # same verdict here, as a code.
  lock = await public_v1.check_period_lock(ctx.session, ctx.company_id, entry_date)
  if lock.get("locked"):
    details: dict[str, Any] = {"reason": lock.get("reason")}
    if lock.get("fiscal_period_id") is not None:
      details["fiscal_period_id"] = lock["fiscal_period_id"]
    details["entry_date"] = entry_date
    return OperationOutcome(ok=False, code="PERIOD_LOCKED", details=details)

  unresolvable = await ledger.find_unresolvable_accounts(ctx.session, ctx.company_id, [line["account_number"] for line in lines])
  if unresolvable:
    return _typed_failure(AccountsNotInChartError(unresolvable))

  return OperationOutcome(
    ok=True,
    dry_run=True,
    preview={
      "journal_entry_id": entry_id,
      "status": "draft",
      "fiscal_period_id": input_.get("fiscal_period_id"),
      "entry_date": entry_date,
      "description": input_.get("description"),
      "voucher_series": input_.get("voucher_series") or existing["voucher_series"] or "A",
      "notes": input_.get("notes") or None,
      "total_debit": total_debit,
      "total_credit": total_credit,
      "lines": [
        {
          "sort_order": i,
          "account_number": line["account_number"],
          "debit_amount": line.get("debit_amount"),
          "credit_amount": line.get("credit_amount"),
          "line_description": line.get("line_description"),
          "dimensions": line.get("dimensions"),
        }
        for i, line in enumerate(lines)
      ],
      "will": "replace the draft header and lines; the draft stays unposted and gets no voucher number until it is committed",
    },
  )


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

  # Notes-only UPDATE through the engine (the only journal writer): the immutability trigger allows exactly this on
  # committed entries.
  try:
    rows = await engine.set_entry_notes(ctx.session, ctx.company_id, entry_id, notes)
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
