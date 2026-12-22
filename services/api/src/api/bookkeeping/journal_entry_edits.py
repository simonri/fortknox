"""Edits that never touch a posted verifikat's bookkeeping fields (port of
src/lib/core/bookkeeping/journal-entry-edits.ts: updateDraftJournalEntry's write path, normalizeNote and
setJournalEntryNote, ported early by bookkeeping.api.02 for the draft PATCH and the notes route; previewDraftUpdate,
the dry run the v1 operation uses, by bookkeeping.api.09):

- editing a DRAFT in place (header and lines) through the engine's update_draft_entry, which refuses anything but a
  draft (a posted entry is corrected with storno or inline rättelse, never edited);
- the internal note (anteckning), annotation metadata the journal_entries immutability trigger allows on posted
  entries too;
- cancelling a DRAFT (v1 DELETE /journal-entries/{id} and the staged gnubok_cancel_draft_entry) through the engine's
  cancel_draft_entry, which refuses anything but a draft (cancelDraftJournalEntry, bookkeeping.delta.26).

Dry runs read and validate only: no header update, no line replacement, no account backfill, no cancel.
"""

from typing import Any, Literal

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
from api.common.errors import is_period_lock_refusal
from api.public_v1 import service as public_v1


def _typed_failure(err: BaseException) -> OperationOutcome:
  return OperationOutcome(ok=False, code=getattr(err, "code", None), error=err)


def _period_locked(lock: dict[str, Any], entry_date: str) -> OperationOutcome:
  """PERIOD_LOCKED with check_period_lock's verdict."""
  details: dict[str, Any] = {"reason": lock.get("reason")}
  if lock.get("fiscal_period_id") is not None:
    details["fiscal_period_id"] = lock["fiscal_period_id"]
  details["entry_date"] = entry_date
  return OperationOutcome(ok=False, code="PERIOD_LOCKED", details=details)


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
    return _period_locked(lock, entry_date)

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


# ── Draft cancel ─────────────────────────────────────────────────────────────────────────────────────────────

# The header v1 GET /journal-entries/{id} answers, without the lines.
CANCEL_DRAFT_HEADER_COLUMNS = (
  "id, fiscal_period_id, voucher_series, voucher_number, entry_date, description, status, source_type, source_id, notes,"
  " reverses_id, reversed_by_id, correction_of_id, created_at, updated_at"
)

_CANCEL_DRAFT_HEADER = f"SELECT {CANCEL_DRAFT_HEADER_COLUMNS} FROM journal_entries WHERE company_id = :c AND id = CAST(CAST(:id AS text) AS uuid)"

# How many of a draft's documents a DRAFT_HAS_DOCUMENTS refusal lists by id.
_DRAFT_DOCUMENTS_LISTED = 20


def _draft_has_documents(entry_id: str, count: int, documents: list[dict[str, Any]]) -> OperationOutcome:
  held = "bilaga som inte kan flyttas" if count == 1 else "bilagor som inte kan flyttas"
  kept = "bilagan finns kvar" if count == 1 else "bilagorna finns kvar"
  return OperationOutcome(
    ok=False,
    code="DRAFT_HAS_DOCUMENTS",
    message_sv=(
      f"Utkastet har {count} {held} om utkastet makuleras. Radera utkastet i Fortknox i stället (Bokföring › verifikationen ›"
      f" Fler alternativ › Radera utkast): {kept} och kan kopplas till en annan verifikation. Eller bokför utkastet."
    ),
    details={"journal_entry_id": entry_id, "document_count": count, "documents": documents},
  )


async def cancel_draft_journal_entry(ctx: OperationContext, entry_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """Cancel an uncommitted DRAFT verifikat through the engine (a compare-and-set on status, so a concurrent commit
  wins). A draft holds no voucher number, so nothing leaves the löpande nummerordning (BFL 5 kap 7 §) and no gap needs
  explaining; the row and its lines stay as cancelled evidence. A posted or reversed entry is refused with
  CANNOT_CANCEL_NON_DRAFT: storno is its only way out. A draft behind a period lock or the company lock date answers
  PERIOD_LOCKED, the verdict the lock triggers would reach, before any write. A draft that holds underlag answers
  DRAFT_HAS_DOCUMENTS and lists them: a cancelled draft's documents can never be linked to another verifikat, while
  deleting the draft in the app (Radera utkast, delete_last_voucher) releases them.

  Already cancelled answers the entry unchanged, on a dry run too: it is the end state the caller asked for."""
  params = {"id": entry_id, "c": ctx.company_id}
  try:
    async with ctx.session.begin_nested():
      row = (await ctx.session.execute(text(_CANCEL_DRAFT_HEADER), params)).mappings().first()
  except DBAPIError as e:
    return OperationOutcome(ok=False, code="BOOKKEEPING_DATABASE_ERROR", error=e)
  if row is None:
    return OperationOutcome(ok=False, code="JOURNAL_ENTRY_NOT_FOUND")
  entry = pg_row(row)

  if entry["status"] == "cancelled":
    return OperationOutcome(ok=True, data=entry)
  if entry["status"] != "draft":
    return OperationOutcome(ok=False, code="CANNOT_CANCEL_NON_DRAFT", details={"currentStatus": entry["status"]})

  # enforce_document_journal_entry_immutability refuses re-pointing a document whose journal_entry_id is set: a
  # cancelled draft would keep its documents forever, and a re-upload dedups back to the stuck row.
  try:
    async with ctx.session.begin_nested():
      docs = (
        (
          await ctx.session.execute(
            text(
              "SELECT id, file_name, count(*) OVER () AS total FROM document_attachments"
              " WHERE company_id = :c AND journal_entry_id = CAST(CAST(:id AS text) AS uuid) AND is_current_version LIMIT :limit"
            ),
            {**params, "limit": _DRAFT_DOCUMENTS_LISTED},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    return OperationOutcome(ok=False, code="BOOKKEEPING_DATABASE_ERROR", error=e)
  if docs:
    return _draft_has_documents(entry_id, docs[0]["total"], [{"document_id": str(d["id"]), "file_name": d["file_name"]} for d in docs])

  # Checked before the dry-run branch so a preview never promises a cancel the lock triggers refuse.
  lock = await public_v1.check_period_lock(ctx.session, ctx.company_id, entry["entry_date"])
  if lock.get("locked"):
    return _period_locked(lock, entry["entry_date"])

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        # `id` is the v1 dry-run key; journal_entry_id names it for agents.
        "id": entry["id"],
        "journal_entry_id": entry["id"],
        "voucher_series": entry["voucher_series"],
        "entry_date": entry["entry_date"],
        "description": entry["description"],
        "source_type": entry["source_type"],
        "status": "cancelled",
        "current_status": entry["status"],
        "would_release_voucher_number": False,
      },
    )

  try:
    cancelled = await engine.cancel_draft_entry(ctx.session, ctx.company_id, ctx.user_id, entry_id)
  except Exception as err:
    if is_bookkeeping_error(err):
      return _typed_failure(err)
    ctx.log.error("cancel draft journal entry failed", error=repr(err), entryId=entry_id)  # noqa: TRY400 - the TS log.error
    return OperationOutcome(ok=False, code="BOOKKEEPING_DATABASE_ERROR", details={"step": "cancel"})
  # Refetch the header columns so the answer has GET's shape rather than every column the engine selected.
  return OperationOutcome(ok=True, data=await _first_row(ctx, _CANCEL_DRAFT_HEADER, params) or cancelled)


# ── Note (anteckning) ────────────────────────────────────────────────────────────────────────────────────────


def normalize_note(notes: str | None) -> str | None:
  """Whitespace-only clears the note: the column never stores a visually empty annotation."""
  return notes if isinstance(notes, str) and notes.strip() != "" else None


_NOTE_PERIOD_LOCKED_SV = {
  "closed": "Perioden är stängd, anteckningen kan inte ändras.",
  "locked": "Perioden är låst, anteckningen kan inte ändras.",
  None: "Perioden är stängd eller låst, anteckningen kan inte ändras.",
}


def _note_period_locked(period_status: Literal["closed", "locked"] | None, details: dict[str, Any]) -> OperationOutcome:
  """A closed or locked period is read-only, the note included: the note lives on the verifikat row, and
  enforce_period_lock (migration 017) refuses every write to a row whose fiscal period is closed or locked, whatever
  changed. This is that refusal as a code and a sentence about the note. The company lock date does not apply: its
  trigger fires on entry_date only, so a note behind it is written."""
  return OperationOutcome(
    ok=False,
    code="JOURNAL_ENTRY_NOTE_PERIOD_LOCKED",
    message_sv=_NOTE_PERIOD_LOCKED_SV[period_status],
    # period_status, not reason: v1 carries the Swedish sentence in details.reason.
    details={**({"period_status": period_status} if period_status else {}), **details},
  )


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
                "SELECT id, voucher_series, voucher_number, entry_date, description, status, notes, fiscal_period_id FROM journal_entries"
                " WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"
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
    entry = pg_row(rows[0])
    # The verdict enforce_period_lock reaches at commit, read off the entry's own period (not the date's), so a staged
    # note is one that can be approved.
    try:
      async with ctx.session.begin_nested():
        period = (
          (
            await ctx.session.execute(
              text("SELECT id, is_closed, locked_at FROM fiscal_periods WHERE id = :p AND company_id = :c"),
              {"p": entry["fiscal_period_id"], "c": ctx.company_id},
            )
          )
          .mappings()
          .first()
        )
    except DBAPIError as e:
      return OperationOutcome(ok=False, code="JOURNAL_ENTRY_NOTE_FAILED", message_sv=get_error_message(e))
    if period is not None and (period["is_closed"] or period["locked_at"]):
      return _note_period_locked(
        "closed" if period["is_closed"] else "locked", {"fiscal_period_id": str(period["id"]), "entry_date": entry["entry_date"]}
      )
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "journal_entry_id": entry["id"],
        "voucher_series": entry["voucher_series"],
        "voucher_number": entry["voucher_number"],
        "entry_date": entry["entry_date"],
        "description": entry["description"],
        "status": entry["status"],
        "old_notes": entry["notes"],
        "new_notes": notes,
      },
    )

  # Notes-only UPDATE through the engine (the only journal writer): the immutability trigger allows exactly this on
  # committed entries. The period lock trigger stays the authority here (a period can be closed between staging and
  # approval); its refusal is put in the note's words.
  try:
    rows = await engine.set_entry_notes(ctx.session, ctx.company_id, entry_id, notes)
  except DBAPIError as e:
    if is_period_lock_refusal(e):
      return _note_period_locked(None, {"journal_entry_id": entry_id})
    return OperationOutcome(ok=False, code="JOURNAL_ENTRY_NOTE_FAILED", message_sv=get_error_message(e))
  # Zero rows = the entry doesn't exist in this company: report it instead of a phantom success.
  if not rows:
    return OperationOutcome(ok=False, code="JOURNAL_ENTRY_NOT_FOUND")
  data = rows[0]
  return OperationOutcome(
    ok=True,
    data={"journal_entry_id": str(data["id"]), "voucher_series": data["voucher_series"], "voucher_number": data["voucher_number"], "notes": notes},
  )
