# ruff: noqa: E501 (the operations' prose, verbatim)
"""Journal entry operations (port of src/lib/operations/journal-entries.ts): the two sanctioned ways to change a POSTED verifikat (inline
rättelse, and a date move through storno and re-post), editing and cancelling a DRAFT, the internal note, the "Inget underlag krävs" flag
and the rättelse log.

Nothing here writes a posted entry any other way (CLAUDE.md hard rule 1). The rules live in api.bookkeeping.journal_entry_corrections,
journal_entry_edits and no_doc_required, shared with the dashboard's routes.

MCP: the three corrections, the batch flag, the draft cancel and the note stage; gnubok_correct_entry stays the storno tool.
"""

from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, create_model

from api.bookkeeping import journal_entry_corrections as corrections
from api.bookkeeping import journal_entry_edits as edits
from api.bookkeeping import no_doc_required as no_doc
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.no_doc_required import NO_DOC_BATCH_MAX
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.api_schemas.journal import CreateJournalEntrySchema, InlineRattelseLineSchema
from api.common.invariants.zod import IsoDateSchema
from api.common.zod import OMIT, RefineCtx, ZBool, ZInt, ZMoney, ZodModel, ZString, ZTrue, max_len, min_len, trim, uuid, zod_refine
from api.operations.books import books_context, books_outcome
from api.operations.types import (
  Fields,
  Operation,
  OperationContext,
  OperationDocs,
  OperationHttpBinding,
  OperationMcpBinding,
  OperationOutcome,
  OperationStage,
  OperationStageExtras,
  fixed_title,
)
from api.reconciliation.voucher_bank_link import link_open_bank_rows_to_corrected_voucher

type _Uuid = Annotated[ZString, uuid()]
type _False = Annotated[Literal[False], BeforeValidator(lambda v: v if isinstance(v, bool) else None)]
type _Reason = Annotated[ZString, trim(), max_len(200)]

_META = {"request_id": "req_…", "api_version": "2026-05-12"}

_INLINE_ENVELOPE_PITFALL = "Inline rättelse is only for an open, unlocked period after the company lock date: otherwise 409 JOURNAL_RATTELSE_PERIOD_LOCKED, and storno (POST /journal-entries/{id}/correct) is the only lawful path (BFL 5 kap 5 §)."
_NO_DOC_BASIS = "BFL 5 kap 6 § requires a verifikation for every affärshändelse; where no external underlag exists (avskrivning, periodisering, internal transfer) the verifikation itself is the documentation. The flag records that judgement and removes the entry from the missing-underlag worklist. It is stored beside the verifikat, which is not changed, and the audit log records who set it."
_REASON_DESCRIPTION = 'Why no external underlag exists, e.g. "Avskrivning enligt plan" (max 200 characters).'


class JournalEntryInput(ZodModel):
  journal_entry_id: _Uuid = Field(description="The verifikat id, from GET /journal-entries or gnubok_query_journal.")


class CorrectMetadataInput(JournalEntryInput):
  description: Annotated[ZString, trim(), min_len(1, "Beskrivningen kan inte vara tom"), max_len(500)] = Field(
    default=OMIT, description="New verifikationstext, at most 500 characters."
  )
  entry_date: IsoDateSchema = Field(default=OMIT, description="New entry date (YYYY-MM-DD), inside the same fiscal period.")

  @zod_refine
  def _changes_something(self) -> None:
    ctx = RefineCtx()
    if self.description is None and self.entry_date is None:
      ctx.add("Minst ett fält måste anges")
    ctx.done()


class CorrectedMetadataOutput(ZodModel):
  changed: ZBool
  log_id: _Uuid | None
  old_description: ZString = OMIT
  new_description: ZString = OMIT
  old_entry_date: ZString = OMIT
  new_entry_date: ZString = OMIT


class StrikeLinesInput(JournalEntryInput):
  strike_line_ids: Annotated[list[_Uuid], max_len(200)] = Field(default=[], description="Ids of the verifikat's lines to strike (journal_entry_lines.id).")
  lines: Annotated[list[InlineRattelseLineSchema], max_len(100)] = Field(
    default=[], description="Replacement lines, SEK only: account_number as a 4-digit string, one non-zero side per line."
  )

  @zod_refine
  def _strikes_or_adds(self) -> None:
    ctx = RefineCtx()
    if not self.strike_line_ids and not self.lines:
      ctx.add("Rättelsen måste stryka eller lägga till minst en rad")
    ctx.done()


class StruckLinesOutput(ZodModel):
  log_id: _Uuid
  struck_count: ZInt
  added_count: ZInt
  total_debit: ZMoney
  total_credit: ZMoney


class RedateInput(JournalEntryInput):
  new_entry_date: IsoDateSchema = Field(description="The correct entry date (YYYY-MM-DD).")
  allow_deep_chain: ZBool = Field(default=OMIT, description="Override the correction-chain depth guard (3+ levels). True only when another layer is intended.")


class RedatedOutput(ZodModel):
  original_id: _Uuid
  reversal_id: _Uuid
  corrected_id: _Uuid
  voucher_series: ZString
  reversal_voucher_number: ZInt
  corrected_voucher_number: ZInt
  new_entry_date: ZString


# Rebuilt from the create schema's fields: source_type, source_id and bank_booking_context are fixed at creation and kept by the engine.
UpdateDraftInput: type[ZodModel] = create_model(
  "UpdateDraftInput",
  __base__=JournalEntryInput,
  **{  # type: ignore[call-overload]
    name: (CreateJournalEntrySchema.model_fields[name].annotation, CreateJournalEntrySchema.model_fields[name])
    for name in ("fiscal_period_id", "entry_date", "description", "voucher_series", "notes", "lines")
  },
)


class DraftLineOutput(ZodModel):
  account_number: ZString
  debit_amount: ZMoney
  credit_amount: ZMoney
  line_description: ZString | None
  dimensions: dict[str, ZString] = Field(
    description='SIE dimension tags, {"<dim_no>": "<code>"}: "1" kostnadsställe, "6" projekt, 20+ custom. {} when untagged.'
  )


class DraftEntryOutput(ZodModel):
  id: _Uuid
  status: ZString
  fiscal_period_id: _Uuid
  entry_date: ZString
  description: ZString
  voucher_series: ZString
  voucher_number: ZInt
  notes: ZString | None
  lines: list[DraftLineOutput]


class CancelledDraftOutput(ZodModel):
  id: _Uuid
  fiscal_period_id: _Uuid
  voucher_series: ZString
  voucher_number: ZInt | None
  entry_date: ZString
  description: ZString
  status: Literal["cancelled"]
  source_type: ZString
  source_id: ZString | None
  notes: ZString | None
  created_at: ZString
  updated_at: ZString


class SetNoteInput(JournalEntryInput):
  notes: Annotated[ZString, max_len(2000)] | None = Field(description="The new note (max 2000 characters); null or blank clears it.")


class NoteOutput(ZodModel):
  journal_entry_id: _Uuid
  voucher_series: ZString | None
  voucher_number: ZInt | None
  notes: ZString | None


class NoDocumentRequiredInput(JournalEntryInput):
  reason: _Reason | None = Field(default=OMIT, description=_REASON_DESCRIPTION)


class NoDocumentRequiredOutput(ZodModel):
  journal_entry_id: _Uuid
  exempted: ZTrue
  reason: ZString | None


class ClearedNoDocumentRequiredOutput(ZodModel):
  journal_entry_id: _Uuid
  exempted: _False
  removed: ZBool


class BatchNoDocumentRequiredInput(ZodModel):
  journal_entry_ids: Annotated[list[_Uuid], min_len(1), max_len(NO_DOC_BATCH_MAX)] = Field(description=f"Verifikat ids, 1 to {NO_DOC_BATCH_MAX}.")
  reason: _Reason | None = Field(default=OMIT, description=_REASON_DESCRIPTION)


class BatchNoDocumentRequiredOutput(ZodModel):
  exempted: ZInt
  journal_entry_ids: list[_Uuid]
  skipped_ids: list[ZString]


class RattelseLogEntry(ZodModel):
  rattelse_id: _Uuid
  rattelse_type: ZString = Field(description="metadata (text/date) or lines (strike and replace).")
  old_description: ZString | None
  new_description: ZString | None
  old_entry_date: ZString | None
  new_entry_date: ZString | None
  struck_lines: list[Fields] | None = Field(description="Snapshots of the struck lines.")
  added_lines: list[Fields] | None = Field(description="The lines added in their place.")
  actor: _Uuid | None
  actor_label: ZString | None = Field(description="Who made the rättelse (profile name or email).")
  created_at: ZString
  source: ZString | None = Field(description="sie_import when the correction history came from an imported SIE file.")
  external_signature: ZString | None = Field(description="Who corrected it in the source system, for SIE-imported history.")


class RattelseLogOutput(ZodModel):
  journal_entry_id: _Uuid
  entries: list[RattelseLogEntry]


async def _meet_open_bank_rows(ctx: OperationContext, journal_entry_id: str) -> None:
  """The verifikat as the rättelse left it meets an open bank row it now books, as a posting does."""
  await link_open_bank_rows_to_corrected_voucher(ctx.session, ctx.company_id, ctx.user_id, journal_entry_id, ctx.log)


def _corrected_metadata(data: Fields) -> Fields:
  changes = ("old_description", "new_description", "old_entry_date", "new_entry_date")
  return {"changed": data.get("changed") is True, "log_id": data.get("log_id"), **{key: str(data[key]) for key in changes if key in data}}


async def _correct_metadata(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  entry_id = input_["journal_entry_id"]
  changes = {"description": input_.get("description"), "entry_date": input_.get("entry_date")}
  outcome = await corrections.correct_journal_entry_metadata(books_context(ctx), entry_id, changes, dry_run=dry_run)
  if outcome.ok and not outcome.dry_run and corrections.rattelse_moved_date(outcome.data):
    await _meet_open_bank_rows(ctx, entry_id)
  return books_outcome(outcome, _corrected_metadata)


def _struck_lines(data: Fields) -> Fields:
  return {"log_id": str(data["log_id"]), **{key: data.get(key) or 0 for key in ("struck_count", "added_count", "total_debit", "total_credit")}}


async def _strike_lines(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  entry_id = input_["journal_entry_id"]
  rattelse = {"strike_line_ids": input_["strike_line_ids"], "lines": input_["lines"]}
  outcome = await corrections.strike_journal_entry_lines(books_context(ctx), entry_id, rattelse, dry_run=dry_run)
  if outcome.ok and not outcome.dry_run:
    await _meet_open_bank_rows(ctx, entry_id)
  return books_outcome(outcome, _struck_lines)


async def _redate(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  entry_id = input_["journal_entry_id"]
  move = {"new_entry_date": input_["new_entry_date"], "allow_deep_chain": input_.get("allow_deep_chain")}
  outcome = await corrections.redate_journal_entry(
    books_context(ctx), entry_id, move, dry_run=dry_run, posting=lambda: {"linkBasis": link_basis_columns("user_created")}
  )
  if outcome.ok and not outcome.dry_run:
    await _meet_open_bank_rows(ctx, outcome.data["corrected"]["id"])

  def moved(data: Fields) -> Fields:
    reversal, corrected = data["reversal"], data["corrected"]
    return {
      "original_id": entry_id,
      "reversal_id": reversal["id"],
      "corrected_id": corrected["id"],
      "voucher_series": corrected["voucher_series"],
      "reversal_voucher_number": reversal["voucher_number"],
      "corrected_voucher_number": corrected["voucher_number"],
      "new_entry_date": corrected["entry_date"],
    }

  return books_outcome(outcome, moved)


def _draft(entry: Mapping[str, Any]) -> Fields:
  return {
    **{key: entry[key] for key in DraftEntryOutput.model_fields if key not in ("notes", "lines")},
    "notes": entry.get("notes"),
    "lines": [
      {
        "account_number": line["account_number"],
        "debit_amount": line["debit_amount"] or 0,
        "credit_amount": line["credit_amount"] or 0,
        "line_description": line.get("line_description"),
        "dimensions": line.get("dimensions") or {},
      }
      for line in entry.get("lines") or []
    ],
  }


async def _update_draft(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  # The engine keeps the stored draft's source_type; the value here only satisfies the shared input.
  draft = {**{key: value for key, value in input_.items() if key != "journal_entry_id"}, "source_type": "manual"}
  return books_outcome(await edits.update_draft_journal_entry(books_context(ctx), input_["journal_entry_id"], draft, dry_run=dry_run), _draft)


async def _cancel_draft(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await edits.cancel_draft_journal_entry(books_context(ctx), input_["journal_entry_id"], dry_run=dry_run)
  # v1 answers an already cancelled draft with the entry, on a dry run too. Here a dry run is the staging preview: refuse instead of
  # staging a cancel that has nothing left to do.
  if dry_run and outcome.ok and not outcome.dry_run:
    return OperationOutcome(ok=False, code="JOURNAL_ENTRY_ALREADY_CANCELLED", details={"journal_entry_id": input_["journal_entry_id"]})
  return books_outcome(outcome, lambda entry: {**entry, "status": "cancelled"})


async def _set_note(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(await edits.set_journal_entry_note(books_context(ctx), input_["journal_entry_id"], input_["notes"], dry_run=dry_run))


async def _set_no_document_required(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(await no_doc.set_no_document_required(books_context(ctx), input_["journal_entry_id"], input_.get("reason"), dry_run=dry_run))


async def _clear_no_document_required(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(await no_doc.clear_no_document_required(books_context(ctx), input_["journal_entry_id"], dry_run=dry_run))


async def _batch_no_document_required(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(await no_doc.batch_set_no_document_required(books_context(ctx), input_["journal_entry_ids"], input_.get("reason"), dry_run=dry_run))


async def _rattelse_log(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  entry_id = input_["journal_entry_id"]
  outcome = await corrections.get_journal_entry_rattelse_log(books_context(ctx), entry_id)
  return books_outcome(
    outcome,
    # Qualified ids for the machine doors; the dashboard reads the service's own rows.
    lambda rows: {"journal_entry_id": entry_id, "entries": [{"rattelse_id": row["id"], **{k: v for k, v in row.items() if k != "id"}} for row in rows]},
  )


def _redate_title(input_: Fields, _preview: Fields | None = None) -> str:
  return f"Flytta verifikat till {input_.get('new_entry_date') or ''}"


def _voucher_label(preview: Fields) -> str:
  """ "A142", or "utkast" for a draft that holds no voucher number yet."""
  return format_voucher(preview) if preview.get("voucher_number") else "utkast"


def _note_title(_input: Fields, preview: Fields | None = None) -> str:
  shown = preview or {}
  cleared = "new_notes" in shown and shown["new_notes"] is None
  return f"{'Rensa anteckning' if cleared else 'Anteckning'} på verifikat {_voucher_label(shown)}"


def _note_preview(_input: Fields, preview: Fields) -> Fields:
  return {
    "journal_entry_id": preview.get("journal_entry_id"),
    "voucher": _voucher_label(preview),
    "entry_description": preview.get("description"),
    "entry_status": preview.get("status"),
    "old_notes": preview.get("old_notes"),
    "new_notes": preview.get("new_notes"),
  }


def _note_extras(_input: Fields, preview: Fields) -> OperationStageExtras:
  entry_date = preview.get("entry_date")
  return {"periodDate": entry_date} if isinstance(entry_date, str) else {}


def _batch_title(input_: Fields, _preview: Fields | None = None) -> str:
  ids = input_.get("journal_entry_ids")
  return f"Inget underlag krävs för {len(set(ids)) if isinstance(ids, list) else 0} verifikat"


JOURNAL_ENTRIES_CORRECT_METADATA = Operation(
  id="journal-entries.correct-metadata",
  kind="write",
  scope="bookkeeping:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Correct the description and/or date of a posted verifikat inside the same verifikat (inline rättelse).",
    description="Metadata rättelse (BFL 5 kap 5 § and 9 §): changes the verifikationstext and/or moves the entry date WITHIN its own fiscal period, without a rättelseverifikation. The correct_entry_metadata RPC writes the old and new values with who and when to the immutable rättelse log (GET /journal-entries/{id}/rattelse-log) before it changes anything. Amounts and accounts are never touched here. Idempotent. Dry-runnable: the dry run checks every rule and shows old and new values without writing.",
    use_when="A posted verifikat in an open, unlocked period has a wrong or unclear description, or a date that is wrong but inside the same fiscal year.",
    do_not_use_for="Moving the entry to another fiscal year (POST /journal-entries/{id}/redate), wrong amounts or accounts (POST /journal-entries/{id}/strike-lines, or /correct once the period is locked), drafts (PATCH /journal-entries/{id}).",
    pitfalls=(
      _INLINE_ENVELOPE_PITFALL,
      "A new date outside the entry's own fiscal period answers 409 JOURNAL_RATTELSE_REFUSED: use /redate for a cross-period move.",
      "Storno entries are never corrected; opening-balance, year-end and VAT-settlement entries keep their date (409 JOURNAL_RATTELSE_REFUSED).",
      "Values equal to the current ones succeed with changed=false and write no log row.",
      "A new date on a booked payroll run's entry returns 409 SALARY_RUN_CORRECTION_OWN_FLOW (error.details.salaryRunId): correct the run through its own correction (error.recovery_hint). Its description alone is still corrected here, and the date once another entry of the run lies in a locked or closed period, or on or before the company lock date.",
    ),
    example={
      "request": {"description": "Hyra lokal september 2026"},
      "response": {
        "data": {
          "changed": True,
          "log_id": "5c1e…",
          "old_description": "Hyra",
          "new_description": "Hyra lokal september 2026",
          "old_entry_date": "2026-09-01",
          "new_entry_date": "2026-09-01",
        },
        "meta": _META,
      },
    },
  ),
  input=CorrectMetadataInput,
  output=CorrectedMetadataOutput,
  error_codes=(
    "JOURNAL_ENTRY_NOT_FOUND",
    "CANNOT_CORRECT_NON_POSTED",
    "SALARY_RUN_CORRECTION_OWN_FLOW",
    "JOURNAL_RATTELSE_REFUSED",
    "JOURNAL_RATTELSE_PERIOD_LOCKED",
    "JOURNAL_RATTELSE_FAILED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/journal-entries/:id/correct-metadata", path_params={"id": "journal_entry_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_correct_entry_metadata",
    title="Correct Voucher Text or Date (Inline Rättelse)",
    description="Stage an inline rättelse of a posted verifikat's description and/or date within the same fiscal period, logged with who and when (BFL 5 kap 5 §). Open, unlocked periods only; amounts are untouched. For another year use gnubok_redate_entry.",
    keywords=(
      "rättelse",
      "rätta verifikationstext",
      "ändra datum verifikat",
      "ändra beskrivning",
      "verifikationstext",
    ),
    stage=OperationStage(
      pending_type="correct_entry_metadata",
      title=fixed_title("Rättelse av verifikationstext/datum"),
    ),
  ),
  run=_correct_metadata,
)


JOURNAL_ENTRIES_STRIKE_LINES = Operation(
  id="journal-entries.strike-lines",
  kind="write",
  scope="bookkeeping:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Strike lines of a posted verifikat and add replacement lines inside the same verifikat (inline rättelse).",
    description="Line rättelse (BFL 5 kap 5 §): removes the listed lines from a posted verifikat and adds replacement lines in the same verifikat, without a rättelseverifikation and without a new voucher number. The correct_entry_lines_inline RPC enforces the envelope (posted, open and unlocked period, after the company lock date, at least two lines left, balanced to the öre, SEK only) and snapshots the struck originals with who and when to the immutable rättelse log, so the original stays readable. Standard BAS accounts missing from the chart are added first. Idempotent. Dry-runnable: the dry run shows the struck, added and resulting lines and writes nothing.",
    use_when='A posted verifikat in an open, unlocked period was booked on the wrong account or with a wrong amount split, e.g. 5410 that should have been 5420, and the user wants it fixed inside the verifikat the way Fortnox "ändra verifikat" does.',
    do_not_use_for="Locked or closed periods (storno: POST /journal-entries/{id}/correct), foreign-currency lines, lines with a linked underlag, storno/year-end/VAT-settlement entries, drafts (PATCH /journal-entries/{id}), or cancelling a whole verifikat (/reverse).",
    pitfalls=(
      _INLINE_ENVELOPE_PITFALL,
      "The resulting verifikat must balance (sum debit = sum credit > 0): 400 JOURNAL_ENTRY_NOT_BALANCED otherwise. Amounts are SEK with at most two decimals; account numbers are 4-digit strings.",
      "strike_line_ids must be ids of this verifikat's lines (GET /journal-entries/{id}); a line in foreign currency or with a linked underlag cannot be struck (409 JOURNAL_RATTELSE_REFUSED).",
      "A verifikat linked to a bank transaction may only change its bank-account net to the linked bank amount; linked customer/supplier payments keep their 15xx/24xx net. The dry run flags bank_anchor_check; the commit is authoritative.",
      "Striking and re-adding identical lines answers 400 MEANINGLESS_CORRECTION.",
      "A booked payroll run's entry returns 409 SALARY_RUN_CORRECTION_OWN_FLOW (error.details.salaryRunId): correct the run through its own correction (error.recovery_hint). Refused only while that correction can act: once another entry of the run lies in a locked or closed period, or on or before the company lock date, the lines are struck here.",
    ),
    example={
      "request": {
        "strike_line_ids": ["4b1f…"],
        "lines": [{"account_number": "5420", "debit_amount": 500, "credit_amount": 0, "line_description": "Programvara"}],
      },
      "response": {"data": {"log_id": "5c1e…", "struck_count": 1, "added_count": 1, "total_debit": 625, "total_credit": 625}, "meta": _META},
    },
  ),
  input=StrikeLinesInput,
  output=StruckLinesOutput,
  error_codes=(
    "JOURNAL_ENTRY_NOT_FOUND",
    "CANNOT_CORRECT_NON_POSTED",
    "JOURNAL_ENTRY_NOT_BALANCED",
    "ACCOUNTS_NOT_IN_CHART",
    "MEANINGLESS_CORRECTION",
    "IMPORT_VAT_WITHOUT_BASE",
    "SALARY_RUN_CORRECTION_OWN_FLOW",
    "JOURNAL_RATTELSE_REFUSED",
    "JOURNAL_RATTELSE_PERIOD_LOCKED",
    "JOURNAL_RATTELSE_FAILED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/journal-entries/:id/strike-lines", path_params={"id": "journal_entry_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_correct_entry_lines",
    title="Correct Voucher Lines (Inline Rättelse)",
    description="Stage an inline rättelse: strike lines of a posted verifikat and add balanced replacement lines in the same verifikat, originals kept in the rättelse log (BFL 5 kap 5 §). Open, unlocked periods, SEK only. Locked: gnubok_correct_entry.",
    keywords=(
      "rättelse",
      "stryk rad",
      "ändra verifikat",
      "fel konto",
      "rätta konto",
      "radrättelse",
    ),
    stage=OperationStage(
      pending_type="correct_entry_lines_inline",
      title=fixed_title("Rättelse av rader i verifikat"),
    ),
  ),
  run=_strike_lines,
)


JOURNAL_ENTRIES_REDATE = Operation(
  id="journal-entries.redate",
  kind="write",
  scope="bookkeeping:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Move a posted verifikat to another date, and thereby another period, by storno and re-post.",
    description='Fixes a verifikat booked on the wrong date or year (e.g. 2026-07-03 that should be 2025-07-03). A posted verifikat is immutable, so this is the dashboard\'s "Flytta till annat datum": a storno of the original is posted on the original date (netting it to zero there) and an identical copy is posted on new_entry_date in the period that covers it, the original is marked reversed, and underlag and bank links follow the copy. The chain original, storno, copy stays linked (BFL 5 kap 5 §). Two voucher numbers are used. Idempotent. Dry-runnable: the dry run shows both verifikat with their lines and posts nothing.',
    use_when="A posted verifikat has the right lines but the wrong date in another fiscal period or year, or the period of its date is past an inline rättelse.",
    do_not_use_for="A date inside the same open period (POST /journal-entries/{id}/correct-metadata keeps one verifikat), wrong lines (/correct), drafts (PATCH /journal-entries/{id}).",
    pitfalls=(
      "The target date must fall in an existing, open, unlocked period: 409 TARGET_PERIOD_CLOSED or TARGET_PERIOD_LOCKED, or 400 NO_OPEN_PERIOD_FOR_DATE (periods are never created here).",
      "The storno lands on the ORIGINAL date: a locked original period answers 400 PERIOD_LOCKED.",
      "The same date answers 400 MEANINGLESS_CORRECTION (details.reason no_date_change).",
      "A chain three or more corrections deep answers 409 CORRECTION_CHAIN_TOO_DEEP; pass allow_deep_chain=true only when another layer is intended.",
    ),
    example={
      "request": {"new_entry_date": "2025-07-03"},
      "response": {
        "data": {
          "original_id": "0e9c…",
          "reversal_id": "4d2a…",
          "corrected_id": "7b3a…",
          "voucher_series": "A",
          "reversal_voucher_number": 144,
          "corrected_voucher_number": 88,
          "new_entry_date": "2025-07-03",
        },
        "meta": _META,
      },
    },
  ),
  input=RedateInput,
  output=RedatedOutput,
  error_codes=(
    "JOURNAL_ENTRY_NOT_FOUND",
    "CANNOT_CORRECT_NON_POSTED",
    "MEANINGLESS_CORRECTION",
    "TARGET_PERIOD_CLOSED",
    "TARGET_PERIOD_LOCKED",
    "NO_OPEN_PERIOD_FOR_DATE",
    "PERIOD_LOCKED",
    "CORRECTION_CHAIN_TOO_DEEP",
    "ACCOUNTS_NOT_IN_CHART",
    "ENTRY_ALREADY_REVERSED",
    "BOOKKEEPING_DATABASE_ERROR",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/journal-entries/:id/redate", path_params={"id": "journal_entry_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_redate_entry",
    title="Move Voucher to Another Date (Storno and Re-post)",
    description="Stage moving a posted verifikat to another date or year: storno on the original date plus an identical copy on the new date, chain linked (BFL 5 kap 5 §). Preview shows both. Same-period date fix: gnubok_correct_entry_metadata.",
    keywords=(
      "flytta verifikat",
      "fel datum",
      "fel år",
      "byt period",
      "ändra datum",
      "omdatera",
    ),
    stage=OperationStage(
      pending_type="redate_entry",
      title=_redate_title,
    ),
  ),
  run=_redate,
)


JOURNAL_ENTRIES_UPDATE_DRAFT = Operation(
  id="journal-entries.update-draft",
  kind="write",
  scope="bookkeeping:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Replace the header and lines of a DRAFT journal entry.",
    description="Edits a draft verifikat in place (fiscal_period_id, entry_date, description, voucher_series, notes and the full line set, which is replaced). Only drafts: a posted entry is refused with 409 CANNOT_EDIT_NON_DRAFT and is corrected with storno or inline rättelse instead. The draft keeps its source_type and source_id and still has no voucher number: POST /journal-entries/{id}/commit posts it. Idempotent. Dry-runnable: the dry run validates balance, period, lock and accounts and writes nothing.",
    use_when="A draft created with POST /journal-entries (or in the dashboard) needs different lines, date or text before it is committed.",
    do_not_use_for="Posted verifikat (use /correct, /strike-lines, /correct-metadata or /redate), or only the note (PATCH /journal-entries/{id}/notes).",
    pitfalls=(
      "Send the COMPLETE line set: lines are replaced, not merged.",
      "Lines must balance (sum debit = sum credit > 0): 400 JOURNAL_ENTRY_NOT_BALANCED.",
      "entry_date must fall inside fiscal_period_id: 400 ENTRY_DATE_OUTSIDE_FISCAL_PERIOD; a locked period answers 400 PERIOD_LOCKED.",
      "A standard BAS account missing from the chart is added at commit time of this edit; a deactivated or unknown account fails with ACCOUNTS_NOT_IN_CHART.",
    ),
    example={
      "request": {
        "fiscal_period_id": "a8f1…",
        "entry_date": "2026-05-12",
        "description": "Bankavgift maj 2026",
        "lines": [{"account_number": "6570", "debit_amount": 60, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 60}],
      },
      "response": {
        "data": {
          "id": "0e9c…",
          "status": "draft",
          "fiscal_period_id": "a8f1…",
          "entry_date": "2026-05-12",
          "description": "Bankavgift maj 2026",
          "voucher_series": "A",
          "voucher_number": 0,
          "notes": None,
          "lines": [
            {"account_number": "6570", "debit_amount": 60, "credit_amount": 0, "line_description": None, "dimensions": {}},
            {"account_number": "1930", "debit_amount": 0, "credit_amount": 60, "line_description": None, "dimensions": {}},
          ],
        },
        "meta": _META,
      },
    },
  ),
  input=UpdateDraftInput,
  output=DraftEntryOutput,
  error_codes=(
    "JOURNAL_ENTRY_NOT_FOUND",
    "CANNOT_EDIT_NON_DRAFT",
    "JOURNAL_ENTRY_NOT_BALANCED",
    "FISCAL_PERIOD_NOT_FOUND",
    "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD",
    "PERIOD_LOCKED",
    "ACCOUNTS_NOT_IN_CHART",
    "JOURNAL_ENTRY_UPDATE_FAILED",
  ),
  http=OperationHttpBinding(method="PATCH", path="/api/v1/companies/:companyId/journal-entries/:id", path_params={"id": "journal_entry_id"}),
  run=_update_draft,
)


JOURNAL_ENTRIES_CANCEL_DRAFT = Operation(
  id="journal-entries.cancel-draft",
  kind="write",
  scope="bookkeeping:write",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Cancel an uncommitted DRAFT verifikat, so it stops blocking the year-end close.",
    description="Flips a draft journal entry to status cancelled through the engine. A draft holds no voucher number, so cancelling it leaves no gap in the löpande nummerordning (BFL 5 kap 7 §) and needs no gap explanation; the row and its lines stay archived as cancelled. Posted and reversed entries are refused with CANNOT_CANCEL_NON_DRAFT: storno them instead. Dry-runnable.",
    use_when="A draft will never be committed (a duplicate, an abandoned import, a draft the agent decided against), typically one gnubok_year_end_readiness lists under drafts with the DRAFT_ENTRIES blocker.",
    do_not_use_for="Undoing a posted verifikat (gnubok_reverse_journal_entry, storno) or editing a draft.",
    pitfalls=(
      "Only status draft can be cancelled: a posted entry answers CANNOT_CANCEL_NON_DRAFT with details.currentStatus.",
      "A draft in a locked or closed period, or behind the company lock date, answers PERIOD_LOCKED: the lock is the user's decision, never lift it to make a cancel fit.",
      "A draft that is already cancelled is not staged again (JOURNAL_ENTRY_ALREADY_CANCELLED): nothing is left to do.",
      "A draft that holds underlag is refused with DRAFT_HAS_DOCUMENTS (details.documents lists them): a cancelled draft's documents can never be moved to another verifikat. The user deletes the draft in Fortknox instead (Bokföring › the verifikat › Fler alternativ › Radera utkast), which keeps the documents so they can be linked to another verifikat, or books it.",
    ),
    example={
      "request": {"journal_entry_id": "0e9c…"},
      "response": {"data": {"id": "0e9c…", "voucher_series": "A", "voucher_number": 0, "entry_date": "2026-05-12", "status": "cancelled"}, "meta": _META},
    },
  ),
  input=JournalEntryInput,
  output=CancelledDraftOutput,
  error_codes=(
    "JOURNAL_ENTRY_NOT_FOUND",
    "CANNOT_CANCEL_NON_DRAFT",
    "PERIOD_LOCKED",
    "JOURNAL_ENTRY_ALREADY_CANCELLED",
    "DRAFT_HAS_DOCUMENTS",
    "BOOKKEEPING_DATABASE_ERROR",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_cancel_draft_entry",
    title="Cancel Draft Journal Entry",
    description="Stage cancelling a DRAFT verifikat (never posted, no voucher number) that blocks year-end as DRAFT_ENTRIES; ids from gnubok_year_end_readiness drafts. The row stays as cancelled, no number gap. Posted entries are refused: storno them.",
    keywords=(
      "utkast",
      "makulera utkast",
      "ta bort utkast",
      "radera utkast",
      "draft",
      "delete draft",
      "discard draft",
    ),
    stage=OperationStage(
      pending_type="cancel_draft_entry",
      title=fixed_title("Makulera utkast till verifikat"),
    ),
  ),
  run=_cancel_draft,
)


JOURNAL_ENTRIES_SET_NOTE = Operation(
  id="journal-entries.set-note",
  kind="write",
  scope="bookkeeping:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Set, replace or clear the internal note (anteckning) on a verifikat.",
    description="The note is annotation metadata beside the verifikat, not räkenskapsinformation: it may be edited on posted entries too, while every bookkeeping field stays immutable (the journal_entries trigger allows a notes-only update and nothing else). null or a blank string clears it. Idempotent. Dry-runnable.",
    use_when="Recording context for a verifikat (who approved it, what an odd booking is about) or clearing an outdated note.",
    do_not_use_for="Changing the verifikationstext (POST /journal-entries/{id}/correct-metadata) or anything that belongs in the books.",
    pitfalls=(
      "At most 2000 characters.",
      "The whole note is replaced, not appended to.",
      "A closed or locked period is read-only, the note included: 409 JOURNAL_ENTRY_NOTE_PERIOD_LOCKED, on the dry run too.",
    ),
    example={
      "request": {"notes": "Godkänd av Anna 2026-09-12"},
      "response": {"data": {"journal_entry_id": "0e9c…", "voucher_series": "A", "voucher_number": 142, "notes": "Godkänd av Anna 2026-09-12"}, "meta": _META},
    },
  ),
  input=SetNoteInput,
  output=NoteOutput,
  error_codes=(
    "JOURNAL_ENTRY_NOT_FOUND",
    "JOURNAL_ENTRY_NOTE_PERIOD_LOCKED",
    "JOURNAL_ENTRY_NOTE_FAILED",
  ),
  http=OperationHttpBinding(method="PATCH", path="/api/v1/companies/:companyId/journal-entries/:id/notes", path_params={"id": "journal_entry_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_set_voucher_note",
    title="Set Voucher Note (Anteckning)",
    description="Stage setting or clearing the internal note (anteckning) on a verifikat in an open period, posted ones too: only the note changes. Read via gnubok_query_journal (entry_notes).",
    visibility="default",
    keywords=(
      "verifikat",
      "anteckning",
      "notering",
    ),
    idempotent_hint=True,
    stage=OperationStage(pending_type="set_voucher_note", title=_note_title, preview=_note_preview, extras=_note_extras),
  ),
  run=_set_note,
)


JOURNAL_ENTRIES_SET_NO_DOCUMENT_REQUIRED = Operation(
  id="journal-entries.set-no-document-required",
  kind="write",
  scope="bookkeeping:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary='Mark a verifikat as "Inget underlag krävs" (no supporting document required).',
    description=f"{_NO_DOC_BASIS} Setting it again replaces the reason. Idempotent. Dry-runnable.",
    use_when="The user confirms a verifikat has no external underlag by nature (avskrivning, periodisering, bokslutspost, transfer between own accounts), or that an imported verifikat's underlag is kept with the earlier books (previous system, byrå or paper), and it should stop showing as missing underlag.",
    do_not_use_for="Hiding a purchase or sale whose receipt or invoice is simply missing: that underlag must be found and attached (POST /documents), not waived.",
    pitfalls=(
      "Only mark what genuinely has no external underlag, or imported underlag the user confirms is kept with the earlier books: a waived receipt is a compliance gap, not a fix.",
      "Undo with DELETE /journal-entries/{id}/no-document-required.",
    ),
    example={
      "request": {"reason": "Avskrivning enligt plan"},
      "response": {"data": {"reason": "Avskrivning enligt plan", "journal_entry_id": "0e9c…", "exempted": True}, "meta": _META},
    },
  ),
  input=NoDocumentRequiredInput,
  output=NoDocumentRequiredOutput,
  error_codes=(
    "JOURNAL_ENTRY_NOT_FOUND",
    "NO_DOC_REQUIRED_FAILED",
  ),
  http=OperationHttpBinding(
    method="POST", path="/api/v1/companies/:companyId/journal-entries/:id/no-document-required", path_params={"id": "journal_entry_id"}
  ),
  run=_set_no_document_required,
)


JOURNAL_ENTRIES_CLEAR_NO_DOCUMENT_REQUIRED = Operation(
  id="journal-entries.clear-no-document-required",
  kind="write",
  scope="bookkeeping:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary='Remove the "Inget underlag krävs" mark from a verifikat.',
    description="The verifikat shows as missing underlag again until a document is attached. Clearing a mark that is not set succeeds with removed=false. Idempotent. Dry-runnable.",
    use_when="A verifikat was marked by mistake and does need an underlag.",
    do_not_use_for="Detaching a document (documents have their own endpoints).",
    pitfalls=("The mark is company-shared: any member with write access may clear it; the audit log records who did.",),
    example={"response": {"data": {"journal_entry_id": "0e9c…", "exempted": False, "removed": True}, "meta": _META}},
  ),
  input=JournalEntryInput,
  output=ClearedNoDocumentRequiredOutput,
  error_codes=("NO_DOC_REQUIRED_FAILED",),
  http=OperationHttpBinding(
    method="DELETE", path="/api/v1/companies/:companyId/journal-entries/:id/no-document-required", path_params={"id": "journal_entry_id"}
  ),
  run=_clear_no_document_required,
)


JOURNAL_ENTRIES_BATCH_NO_DOCUMENT_REQUIRED = Operation(
  id="journal-entries.batch-no-document-required",
  kind="write",
  scope="bookkeeping:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary='Mark many posted verifikat as "Inget underlag krävs" in one call.',
    description=f"{_NO_DOC_BASIS} Only posted verifikat of this company whose type normally needs an underlag are marked; every other id is returned in skipped_ids, never an error. Already-marked entries keep their existing reason. At most {NO_DOC_BATCH_MAX} ids. Idempotent. Dry-runnable: the dry run lists what would be marked and what is skipped.",
    use_when='Clearing many entries out of the missing-underlag worklist after the user has reviewed them: entries with no external underlag by nature, or SIE-imported verifikat whose underlag the user confirms is kept with the earlier books (reason "Underlag arkiverat utanför Fortknox (tidigare system eller papper)").',
    do_not_use_for="Waiving receipts that are missing: find and attach them instead.",
    pitfalls=(
      "Check data.skipped_ids: drafts, reversed entries, other companies' ids and entry types that never need an underlag are skipped.",
      "data.exempted counts the ids processed, including ones already marked.",
    ),
    example={
      "request": {"journal_entry_ids": ["0e9c…", "7b3a…"], "reason": "Bokslutspost, egen handling"},
      "response": {"data": {"exempted": 1, "journal_entry_ids": ["0e9c…"], "skipped_ids": ["7b3a…"]}, "meta": _META},
    },
  ),
  input=BatchNoDocumentRequiredInput,
  output=BatchNoDocumentRequiredOutput,
  error_codes=("NO_DOC_REQUIRED_FAILED",),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/journal-entries/no-document-required"),
  mcp=OperationMcpBinding(
    name="gnubok_mark_no_document_required",
    title="Mark Vouchers as No Underlag Required",
    description='Stage "Inget underlag krävs" on posted verifikat: none by nature (avskrivning, periodisering, bokslutspost), or imported ones whose underlag the user confirms is kept with the earlier books. Never for a missing receipt.',
    keywords=(
      "inget underlag krävs",
      "saknat underlag",
      "underlag saknas",
      "egen handling",
      "utan underlag",
      "waive",
      "waiver",
      "not required",
      "no document needed",
    ),
    stage=OperationStage(
      pending_type="mark_no_document_required",
      title=_batch_title,
    ),
  ),
  run=_batch_no_document_required,
)


JOURNAL_ENTRIES_RATTELSE_LOG = Operation(
  id="journal-entries.rattelse-log",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Read the inline rättelse history of a verifikat, newest first.",
    description="The immutable who/when trail behind every metadata rättelse and line strike on the verifikat (BFL 5 kap 5 §): old and new text and date, snapshots of struck and added lines, the actor and when. Rows with source sie_import carry correction history from an imported SIE file (#BTRANS/#RTRANS) and name the corrector in external_signature. Storno corrections are not here: they are separate verifikat linked by reverses_id/correction_of_id.",
    use_when="Explaining how a verifikat came to look as it does, or checking what an inline rättelse changed before correcting it again.",
    do_not_use_for="Storno chains (read the linked verifikat) or the company-wide change history (behandlingshistorik report).",
    pitfalls=("An entry of another company answers 404, never an empty list.",),
    example={
      "response": {
        "data": {
          "journal_entry_id": "7b3a…",
          "entries": [
            {
              "rattelse_id": "5c1e…",
              "rattelse_type": "lines",
              "old_description": None,
              "new_description": None,
              "old_entry_date": None,
              "new_entry_date": None,
              "struck_lines": [{"account_number": "5410", "debit_amount": 500, "credit_amount": 0}],
              "added_lines": [{"account_number": "5420", "debit_amount": 500, "credit_amount": 0}],
              "actor": "9d2b…",
              "actor_label": "Anna Svensson",
              "created_at": "2026-09-12T08:14:00Z",
              "source": None,
              "external_signature": None,
            }
          ],
        },
        "meta": _META,
      }
    },
  ),
  input=JournalEntryInput,
  output=RattelseLogOutput,
  error_codes=(
    "JOURNAL_ENTRY_NOT_FOUND",
    "JOURNAL_RATTELSE_LOG_FAILED",
  ),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/journal-entries/:id/rattelse-log", path_params={"id": "journal_entry_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_get_rattelse_log",
    title="Voucher Rättelse Log",
    description="Read the who/when history of inline rättelser on one verifikat (text/date changes, struck and added lines), newest first. Storno corrections are separate verifikat, not listed here.",
    keywords=(
      "rättelsehistorik",
      "rättelselogg",
      "vem ändrade",
      "strukna rader",
      "ändringshistorik verifikat",
    ),
  ),
  run=_rattelse_log,
)


JOURNAL_ENTRY_OPERATIONS: tuple[Operation, ...] = (
  JOURNAL_ENTRIES_UPDATE_DRAFT,
  JOURNAL_ENTRIES_CANCEL_DRAFT,
  JOURNAL_ENTRIES_SET_NOTE,
  JOURNAL_ENTRIES_CORRECT_METADATA,
  JOURNAL_ENTRIES_STRIKE_LINES,
  JOURNAL_ENTRIES_REDATE,
  JOURNAL_ENTRIES_SET_NO_DOCUMENT_REQUIRED,
  JOURNAL_ENTRIES_CLEAR_NO_DOCUMENT_REQUIRED,
  JOURNAL_ENTRIES_BATCH_NO_DOCUMENT_REQUIRED,
  JOURNAL_ENTRIES_RATTELSE_LOG,
)
