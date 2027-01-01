# ruff: noqa: E501 (the operations' prose, verbatim)
"""Import follow-up operations (port of src/lib/operations/imports.ts): undo a bank file import, and undo or resume a durable SIE import.
Neither undo ever deletes a posted verifikat:

- a bank file undo deletes only the batch's unbooked rows and reports the booked ones as skipped (api.sie.bank_file.undo);
- an SIE undo queues a batch storno: every entry the import posted gets a reversing entry and stays in the ledger
  (api.sie.job_actions).

MCP: both undos stage (gnubok_undo_bank_import, gnubok_undo_sie_import). The SIE resume is v1 only. Confirming the opening balance review
an SIE import raises on the next year is MCP only and staged (gnubok_acknowledge_opening_balance_review): the dashboard's review dialog
runs the same service (api.sie.opening_balance.review)."""

from typing import Annotated, Literal

from pydantic import Field

from api.common.format import format_currency
from api.common.js_error import js_str
from api.common.zod import OMIT, RefineCtx, ZNumber, ZodModel, ZString, ZTrue, max_len, uuid, zod_refine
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
from api.sie import service as sie
from api.sie.bank_file.undo import undo_bank_import
from api.sie.job_actions import SIEJobActionKind, request_sie_import_action

type _Uuid = Annotated[ZString, uuid()]

_META = {"request_id": "req_…", "api_version": "2026-05-12"}


class UndoBankImportInput(ZodModel):
  bank_file_import_id: _Uuid = Field(default=OMIT, description="Or transaction_id of any row it created.")
  transaction_id: _Uuid = OMIT

  @zod_refine
  def _names_the_import_once(self) -> None:
    ctx = RefineCtx()
    if bool(self.bank_file_import_id) == bool(self.transaction_id):
      ctx.add("Send bank_file_import_id or transaction_id, not both.")
    ctx.done()


class UndoneBankImportOutput(ZodModel):
  bank_file_import_id: _Uuid
  deleted_transactions: ZNumber
  skipped_booked: ZNumber = Field(description="Booked or verifikat-linked rows left untouched.")
  skipped_match_history: ZNumber = Field(description="Unbooked rows kept because their match history is append-only.")


class SIEImportInput(ZodModel):
  import_id: _Uuid = Field(description="The SIE import id (operation_id from POST /imports/sie).")


class UndoSIEImportInput(SIEImportInput):
  reason: Annotated[ZString, max_len(500)] = Field(default=OMIT, description="Why: shown to the approver, not stored.")


class SIEActionOutput(ZodModel):
  import_id: _Uuid
  action: Literal["undo", "resume"]
  state: ZString = Field(description="The job state after the request, e.g. undoing, running, undone, completed.")
  phase: ZString | None
  accepted: ZTrue


class AcknowledgeOpeningBalanceReviewInput(ZodModel):
  fiscal_period_id: _Uuid = Field(
    description="The year whose IB waits for review: opening_balance_review.fiscal_period_id in gnubok_sie_import_status, or the year the banner names (gnubok_list_fiscal_periods)."
  )
  review_token: _Uuid = Field(
    default=OMIT, description="opening_balance_review.review_token from gnubok_sie_import_status. Omit to take the year's open review."
  )
  opening_balance_entry_id: _Uuid | None = Field(
    default=None, description="The IB verifikat that was reviewed (null when the year has none). Omit to take the year's current one."
  )


class AcknowledgedOpeningBalanceReviewOutput(ZodModel):
  fiscal_period_id: _Uuid
  period_name: ZString
  reviewed: ZTrue


async def _undo_bank_import(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await undo_bank_import(books_context(ctx), input_.get("bank_file_import_id"), transaction_id=input_.get("transaction_id"), dry_run=dry_run)


async def _sie_action(ctx: OperationContext, import_id: str, action: SIEJobActionKind, *, dry_run: bool) -> OperationOutcome:
  outcome = await request_sie_import_action(ctx.session, ctx.company_id, ctx.user_id, import_id, action, dry_run=dry_run)
  if outcome.ok and not outcome.dry_run:
    sie.run_sie_worker_after_commit(outcome.data["import_id"])
  return outcome


async def _undo_sie_import(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await _sie_action(ctx, input_["import_id"], "undo", dry_run=dry_run)


async def _resume_sie_import(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await _sie_action(ctx, input_["import_id"], "resume", dry_run=dry_run)


async def _acknowledge_review(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(await sie.acknowledge_opening_balance_review(books_context(ctx), input_, dry_run=dry_run))


def _pin_bank_import(input_: Fields, preview: Fields) -> Fields:
  """An agent sees transaction ids, not import ids: the approval commits the import the dry run resolved, never a re-lookup."""
  return {"bank_file_import_id": preview.get("bank_file_import_id") or input_.get("bank_file_import_id")}


def _undo_sie_title(_input: Fields, preview: Fields | None = None) -> str:
  filename = (preview or {}).get("filename")
  return f"Ångra SIE-import: {filename}" if filename else "Ångra SIE-import"


def _undo_sie_preview(input_: Fields, preview: Fields) -> Fields:
  start, end = preview.get("fiscal_year_start"), preview.get("fiscal_year_end")
  return {
    "import_id": preview.get("import_id"),
    "filename": preview.get("filename"),
    "fiscal_year": f"{start} till {end}" if start and end else None,
    "voucher_count": preview.get("posted_entries_to_reverse"),
    "reason": input_.get("reason"),
    "will": f"Nothing to undo: the import is already {preview['current_state']}."
    if preview.get("would_change") is False
    else "Reverse exactly this batch with storno, retain documents and history, and release the period hold only when every undo checkpoint completes.",
  }


def _undo_sie_extras(_input: Fields, _preview: Fields) -> OperationStageExtras:
  return {"next": {"description": "Poll until undone before submitting a new execution with corrected mappings.", "tool": "gnubok_sie_import_status"}}


def _review_title(_input: Fields, preview: Fields | None = None) -> str:
  name = (preview or {}).get("period_name")
  return f"Bekräfta granskningen av ingående balanser för {'räkenskapsåret' if name is None else js_str(name)}"


def _pin_review(input_: Fields, preview: Fields) -> Fields:
  """The approval confirms the review the preview compared, never one a later import raised or an IB corrected since."""
  return {
    "fiscal_period_id": input_["fiscal_period_id"],
    "review_token": preview.get("review_token"),
    "opening_balance_entry_id": preview.get("opening_balance_entry_id"),
  }


def _review_preview(_input: Fields, preview: Fields) -> Fields:
  """Labelled facts for the approval card, and the dry run's per-account rows (previous_ub_net, current_ib_net, difference = UB minus IB)
  for the agent."""
  discrepancies = preview["discrepancies"] if isinstance(preview.get("discrepancies"), list) else []
  matches = preview.get("ib_matches_previous_ub") is True
  return {
    "fiscal_period_id": preview.get("fiscal_period_id"),
    "review_token": preview.get("review_token"),
    "opening_balance_entry_id": preview.get("opening_balance_entry_id"),
    "fiscal_year": preview.get("period_name"),
    "previous_fiscal_year": preview.get("previous_period_name"),
    "ib_matches_previous_ub": matches,
    "compared_accounts": preview.get("checked_accounts"),
    # Öre shown: a difference can be a few öre.
    "opening_balance_differences": [
      f"{row['account_number']}: {format_currency(row['difference'], 'SEK', minimum_fraction_digits=2)}" for row in discrepancies
    ],
    "discrepancies": discrepancies,
    "will": "Confirm the review and clear it: the IB equals the previous year's UB on every account. No verifikat changes."
    if matches
    else "Confirm the review and clear it although the IB differs from the previous year's UB on the accounts in discrepancies. No verifikat changes: correct the IB first if the differences are wrong.",
  }


IMPORTS_BANK_UNDO = Operation(
  id="imports.bank.undo",
  kind="write",
  scope="transactions:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Undo a bank file import: delete the rows it created that are still unbooked.",
    description="Hard-deletes every transaction the import created that is still unbooked (ignored rows included) and marks the import undone, so the same file can be imported again. Rows that are booked or linked to a verifikat, and rows with payment match history, are never touched: they are counted in skipped_booked and skipped_match_history, and their verifikat stay as they are (unlink or reverse them separately). Owner/admin only. Idempotent. Dry-runnable (the dry run counts what would be deleted and skipped).",
    use_when="The wrong file, the wrong account or a duplicate file was imported and its rows should go.",
    do_not_use_for="Removing single rows (DELETE /transactions/{id} for manual rows; ignore bank rows), bank-feed rows (they have no import), or SIE imports (POST /imports/sie/{id}/undo).",
    pitfalls=(
      "Only a completed import can be undone: 409 BANK_FILE_UNDO_NOT_COMPLETED otherwise.",
      "Owner or admin only: a member key gets 403 BANK_FILE_UNDO_FORBIDDEN.",
      "Booked rows survive the undo (skipped_booked > 0): to remove them, reverse their verifikat first, then delete or ignore the rows.",
      "Imports made before rows were stamped with their import id delete nothing (deleted_transactions 0).",
      "transaction_id (any row the import created) stands in for the import id over MCP, where import ids are not listed; the staged undo is pinned to the import it resolved to. Over v1 the path names the import: a body transaction_id is refused.",
    ),
    example={
      "request": {},
      "response": {"data": {"bank_file_import_id": "9a8b…", "deleted_transactions": 212, "skipped_booked": 3, "skipped_match_history": 0}, "meta": _META},
    },
  ),
  input=UndoBankImportInput,
  output=UndoneBankImportOutput,
  error_codes=(
    "BANK_FILE_UNDO_NOT_FOUND",
    "BANK_FILE_UNDO_FORBIDDEN",
    "BANK_FILE_UNDO_NOT_COMPLETED",
    "BANK_FILE_UNDO_FAILED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/imports/bank/:id/undo", path_params={"id": "bank_file_import_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_undo_bank_import",
    title="Undo Bank Import",
    description="Stage undoing a bank file import: deletes its still-unbooked rows and marks it undone for re-import. Booked rows and their verifikat stay (counted as skipped). Owner/admin only.",
    keywords=(
      "ångra bankimport",
      "ångra import",
      "bankfil",
      "fel fil importerad",
      "ta bort importerade transaktioner",
    ),
    stage=OperationStage(pending_type="undo_bank_import", title=fixed_title("Ångra bankfilsimport"), pin_params=_pin_bank_import),
  ),
  run=_undo_bank_import,
)

IMPORTS_SIE_UNDO = Operation(
  id="imports.sie.undo",
  kind="write",
  scope="bookkeeping:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Undo an SIE import by batch storno: every entry it posted is reversed, nothing is deleted.",
    description="Queues a batch storno of the import: each verifikat the import posted gets a reversing entry (BFL 5 kap 5 §) and the originals stay in the ledger. Asynchronous: the answer carries state \"undoing\" and the worker finishes in the background (state \"undone\"). Refused while another SIE run is active, while a reversal of an imported voucher is already in progress, while an imported voucher has a live correction, or when a date a storno must carry is locked (the fiscal year is closed or locked, or the company lock date covers it). Owner/admin only. Idempotent. Dry-runnable (the dry run counts the entries that would be reversed).",
    use_when="An SIE file was imported into the wrong company or year, or with a wrong mapping, and its entries must be cancelled before a corrected import.",
    do_not_use_for="Removing single vouchers (POST /journal-entries/{id}/reverse), bank file imports (POST /imports/bank/{id}/undo), or legacy imports made before durable jobs (409 SIE_IMPORT_LEGACY_REVIEW_REQUIRED: review them in the app).",
    pitfalls=(
      "Nothing is deleted: the ledger keeps both the imported entries and their reversals, and voucher numbers are never reused.",
      "Each storno is dated like the voucher it reverses. A closed or locked fiscal year, or a company lock date on or after the first imported voucher, returns 409 SIE_IMPORT_PERIOD_LOCKED before anything is queued; details.reason names the locked range and what to unlock (the user's decision).",
      "Another active run or a live correction returns 409 SIE_IMPORT_ACTION_CONFLICT with details.reason.",
      "Owner or admin only: a member key gets 403 FORBIDDEN.",
      "Undoing an already undone import answers its state unchanged.",
    ),
    example={
      "request": {"reason": "Importerad till fel räkenskapsår"},
      "response": {"data": {"accepted": True, "action": "undo", "import_id": "7ce9…", "phase": "undo", "state": "undoing"}, "meta": _META},
    },
  ),
  input=UndoSIEImportInput,
  output=SIEActionOutput,
  error_codes=(
    "NOT_FOUND",
    "FORBIDDEN",
    "SIE_IMPORT_LEGACY_REVIEW_REQUIRED",
    "SIE_IMPORT_PERIOD_LOCKED",
    "SIE_IMPORT_ACTION_CONFLICT",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/imports/sie/:id/undo", path_params={"id": "import_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_undo_sie_import",
    title="Undo SIE Import",
    description="Stage batch undo of a completed or unfinished durable SIE import. Approval queues storno, retaining documents and history. Period must be open.",
    visibility="default",
    destructive_hint=True,
    keywords=(
      "sie",
      "ångra import",
    ),
    stage=OperationStage(pending_type="undo_sie_import", title=_undo_sie_title, preview=_undo_sie_preview, extras=_undo_sie_extras),
  ),
  run=_undo_sie_import,
)

IMPORTS_SIE_RESUME = Operation(
  id="imports.sie.resume",
  kind="write",
  scope="bookkeeping:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Resume an interrupted SIE import from where it stopped.",
    description="Re-queues a paused or interrupted durable SIE import (or an interrupted undo) so the worker continues from the last committed chunk; entries already posted are not posted again. A finished run (completed, undone, failed) is answered unchanged. Allowed to the user who ran the import and to owners/admins. Idempotent. Dry-runnable.",
    use_when="An SIE import stopped part-way (state paused, or running with no progress) and should continue.",
    do_not_use_for="Starting a new import (POST /imports/sie) or cancelling one (POST /imports/sie/{id}/undo).",
    pitfalls=(
      "Another user's import needs an owner or admin key: 403 FORBIDDEN otherwise.",
      "Legacy imports made before durable jobs return 409 SIE_IMPORT_LEGACY_REVIEW_REQUIRED.",
      "Resuming an undo that a lock stopped returns 409 SIE_IMPORT_PERIOD_LOCKED until the user unlocks the range in details.reason; it then continues from the last committed chunk.",
    ),
    example={"response": {"data": {"accepted": True, "action": "resume", "import_id": "7ce9…", "phase": "vouchers", "state": "running"}, "meta": _META}},
  ),
  input=SIEImportInput,
  output=SIEActionOutput,
  error_codes=(
    "NOT_FOUND",
    "FORBIDDEN",
    "SIE_IMPORT_LEGACY_REVIEW_REQUIRED",
    "SIE_IMPORT_PERIOD_LOCKED",
    "SIE_IMPORT_ACTION_CONFLICT",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/imports/sie/:id/resume", path_params={"id": "import_id"}),
  run=_resume_sie_import,
)

IMPORTS_OPENING_BALANCE_REVIEW_ACKNOWLEDGE = Operation(
  id="imports.opening-balance-review.acknowledge",
  kind="write",
  scope="bookkeeping:write",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Confirm the review of a year's ingående balanser that an SIE import of the year before raised.",
    description="An SIE import, or its undo, flags the year after the imported year for review: that year's IB was not changed automatically and may no longer equal the changed year's utgående balanser. Confirming clears the review (the banner \"Granska ingående balanser\" and opening_balance_review in gnubok_sie_import_status) and records who confirmed it and when; no verifikat changes. The dry run compares the year's IB with the year before's UB per balance-sheet account, as GET /reports/continuity-check does, and lists every difference. As in the review dialog, a review can be confirmed with differences, so correct the IB first when they are wrong. Owner/admin only.",
    use_when="The banner \"Granska ingående balanser för ...\" shows, or gnubok_sie_import_status answers opening_balance_review with open true, and the year's IB has been checked against the year before's UB.",
    do_not_use_for="Changing an IB (gnubok_correct_opening_balances for a booked one, gnubok_set_opening_balances_manual for a year without one), or a year with no open review (OB_REVIEW_NOT_PENDING).",
    pitfalls=(
      "Read discrepancies in the preview before staging: confirming leaves the IB as it is. When an account differs and should not, correct the IB (gnubok_correct_opening_balances) and preview again.",
      "The staged confirmation is pinned to the review and the IB verifikat the preview read: a new import or a corrected IB before the approval answers 409 OB_REVIEW_CHANGED; preview again.",
      "A year with no open review answers 409 OB_REVIEW_NOT_PENDING; an SIE import still running at the approval answers 409 OB_REVIEW_IMPORT_RUNNING.",
      "Owner or admin only: 403 FORBIDDEN otherwise.",
    ),
    example={
      "request": {"fiscal_period_id": "7b3a…"},
      "response": {"data": {"fiscal_period_id": "7b3a…", "period_name": "Räkenskapsår 2026", "reviewed": True}, "meta": _META},
    },
  ),
  input=AcknowledgeOpeningBalanceReviewInput,
  output=AcknowledgedOpeningBalanceReviewOutput,
  error_codes=(
    "OB_PERIOD_NOT_FOUND",
    "OB_REVIEW_NOT_PENDING",
    "OB_REVIEW_CHANGED",
    "OB_REVIEW_IMPORT_RUNNING",
    "FORBIDDEN",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_acknowledge_opening_balance_review",
    title="Confirm Opening Balance Review (Granska Ingående Balanser)",
    description="Stage confirming the opening balance review an SIE import raised (banner \"Granska ingående balanser\"). The preview compares the year's IB with the prior year's UB per account and lists differences: correct those first (gnubok_correct_opening_balances).",
    keywords=(
      "granska ingående balanser",
      "granskning ingående balans",
      "kvittera granskning",
      "bekräfta granskning",
      "ingående balans",
      "utgående balans",
      "ib ub",
      "sie",
      "reviewtoken",
      "nextperiodopeningbalancereview",
    ),
    stage=OperationStage(pending_type="acknowledge_opening_balance_review", title=_review_title, pin_params=_pin_review, preview=_review_preview),
  ),
  run=_acknowledge_review,
)


IMPORT_OPERATIONS: tuple[Operation, ...] = (
  IMPORTS_BANK_UNDO,
  IMPORTS_SIE_UNDO,
  IMPORTS_SIE_RESUME,
  IMPORTS_OPENING_BALANCE_REVIEW_ACKNOWLEDGE,
)
