# ruff: noqa: E501 (the operations' prose, verbatim)
"""Räkenskapsår (fiscal year) operations (port of src/lib/operations/fiscal-periods.ts): create, edit, unlock, remove an empty first
year, and the klarmarkera pair for migrated years (mark closed in the previous system, undo that). The rules live in
api.bookkeeping.fiscal_year_service; lock, close and year-end keep their hand-written v1 routes.

MCP: fiscal-periods.unlock is gnubok_unlock_period, staged as unlock_period.
"""

from collections.abc import Mapping
from typing import Annotated, Any

from pydantic import Field

from api.bookkeeping import fiscal_year_service as fiscal_years
from api.common.invariants.zod import IsoDateSchema
from api.common.js_error import UNDEFINED, js_str
from api.common.zod import OMIT, RefineCtx, ZBool, ZodModel, ZString, max_len, min_len, trim, uuid, zod_refine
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

type _Uuid = Annotated[ZString, uuid()]
type _Name = Annotated[ZString, trim(), min_len(1), max_len(100)]


class FiscalPeriodOutput(ZodModel):
  id: _Uuid
  name: ZString
  period_start: ZString
  period_end: ZString
  is_closed: ZBool
  closed_at: ZString | None
  closed_externally: ZBool
  locked_at: ZString | None
  previous_period_id: _Uuid | None
  created_at: ZString


class CreatedFiscalPeriodOutput(ZodModel):
  fiscal_period: FiscalPeriodOutput


class CreateFiscalPeriodInput(ZodModel):
  name: _Name = Field(description='Display name, e.g. "Räkenskapsår 2027".')
  period_start: IsoDateSchema = Field(description="First day, YYYY-MM-DD.")
  period_end: IsoDateSchema = Field(description="Last day, YYYY-MM-DD (a month end).")

  @zod_refine
  def _ends_after_it_starts(self) -> None:
    ctx = RefineCtx()
    if not self.period_start < self.period_end:
      ctx.add("period_end must be after period_start.", ["period_end"])
    ctx.done()


class FiscalPeriodInput(ZodModel):
  fiscal_period_id: _Uuid = Field(description="The räkenskapsår id, from GET /fiscal-periods.")


class UpdateFiscalPeriodInput(FiscalPeriodInput):
  name: _Name = OMIT
  period_start: IsoDateSchema = OMIT
  period_end: IsoDateSchema = OMIT

  @zod_refine
  def _sends_a_field(self) -> None:
    ctx = RefineCtx()
    if not self.model_fields_set - {"fiscal_period_id"}:
      ctx.add("Send at least one of name, period_start, period_end.")
    ctx.done()


def _public(row: Mapping[str, Any]) -> Fields:
  """The public columns of a period row, which also carries user and company ids and review tokens."""
  return {name: row[name] for name in FiscalPeriodOutput.model_fields} | {"closed_externally": row["closed_externally"] or False}


async def _create(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await fiscal_years.create_fiscal_period(books_context(ctx), input_, dry_run=dry_run)
  return books_outcome(outcome, lambda created: {"fiscal_period": _public(created["fiscal_period"])})


async def _update(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  changes = {key: value for key, value in input_.items() if key != "fiscal_period_id"}
  return books_outcome(await fiscal_years.update_fiscal_period(books_context(ctx), input_["fiscal_period_id"], changes, dry_run=dry_run), _public)


async def _unlock(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(await fiscal_years.unlock_fiscal_period(books_context(ctx), input_["fiscal_period_id"], dry_run=dry_run), _public)


async def _close_external(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(await fiscal_years.close_fiscal_period_externally(books_context(ctx), input_["fiscal_period_id"], dry_run=dry_run), _public)


async def _reopen_external(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await fiscal_years.reopen_externally_closed_fiscal_period(books_context(ctx), input_["fiscal_period_id"], dry_run=dry_run)
  return books_outcome(outcome, _public)


async def _delete(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(await fiscal_years.delete_empty_fiscal_period(books_context(ctx), input_["fiscal_period_id"], dry_run=dry_run), _public)


def _named_year(preview: Fields | None) -> str:
  name, start, end = (js_str((preview or {}).get(key, UNDEFINED)) for key in ("name", "period_start", "period_end"))
  return f"{name} ({start} till {end})"


def _unlock_preview(_input: Fields, preview: Fields) -> Fields:
  return {
    "period_name": preview["name"],
    "period_start": preview["period_start"],
    "period_end": preview["period_end"],
    "locked_at": preview["locked_at"],
    "will": "clear locked_at: new entries can be posted into the period again",
  }


def _unlock_extras(input_: Fields, _preview: Fields) -> OperationStageExtras:
  return {
    "next": {
      "description": "After approval, post the rättelse via gnubok_correct_entry or new entries via gnubok_create_voucher, then re-lock with gnubok_lock_period.",
      "tool": "gnubok_lock_period",
      "args": {"fiscal_period_id": input_["fiscal_period_id"]},
    }
  }


_META = {"request_id": "req_…", "api_version": "2026-05-12"}

_PERIOD_EXAMPLE: Fields = {
  "id": "a8f1…",
  "name": "Räkenskapsår 2027",
  "period_start": "2027-01-01",
  "period_end": "2027-12-31",
  "is_closed": False,
  "closed_at": None,
  "closed_externally": False,
  "locked_at": None,
  "previous_period_id": "5c2e…",
  "created_at": "2026-12-01T09:00:00Z",
}
FISCAL_PERIODS_CREATE = Operation(
  id="fiscal-periods.create",
  kind="write",
  scope="bookkeeping:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Create a fiscal year (räkenskapsår).",
    description="Creates a räkenskapsår and links it into the continuity chain (previous_period_id, BFNAR 2013:2). The year must be at most 18 months, end on a month end, and start on the 1st unless it becomes the earliest year (BFL 3 kap. 1 and 3 §§); for an enskild firma it ends on 31 December and only the earliest year may start after 1 January. It must be contiguous with its neighbours: appended, it starts the day after the latest year ends; filling a gap of at most 18 months, it also ends the day before the next year starts; a longer gap is filled one year at a time from its oldest end; prepended, it ends the day before the earliest year starts. A still-open prior year does not block: the 201 carries a PRIOR_FISCAL_YEAR_STILL_OPEN warning. Idempotent. Dry-runnable.",
    use_when="The company needs the next räkenskapsår to book in (e.g. January arrives), or an earlier year must exist before its SIE file or opening balances can be imported.",
    do_not_use_for="Closing the prior year (run the year-end), or changing an existing year (PATCH /fiscal-periods/{id}).",
    pitfalls=(
      "A start that does not continue the preceding year answers 400 FISCAL_PERIOD_NOT_CONTIGUOUS with details.expected_start (or details.expected_end): retry with that date.",
      "A gap of more than 18 months between two years takes several creates, since one year over all of it answers 400 FISCAL_PERIOD_TOO_LONG: create a 12-month year starting on details.expected_start, then the next, until the last one ends on details.gap_end. The year that closes the gap becomes the previous year of the one after it.",
      "Overlapping an existing year answers 409 FISCAL_PERIOD_OVERLAP.",
      "An enskild firma uses the calendar year: any other year answers 400 FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR, with details.rule end_31_december or start_1_january.",
      "There is no delete: a wrong year can be re-dated with PATCH only while nothing is posted in it.",
    ),
    example={
      "request": {"name": "Räkenskapsår 2027", "period_start": "2027-01-01", "period_end": "2027-12-31"},
      "response": {"data": {"fiscal_period": _PERIOD_EXAMPLE}, "meta": _META},
    },
  ),
  input=CreateFiscalPeriodInput,
  output=CreatedFiscalPeriodOutput,
  error_codes=(
    "FISCAL_PERIOD_INVALID_DATES",
    "FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR",
    "FISCAL_PERIOD_START_NOT_FIRST_OF_MONTH",
    "FISCAL_PERIOD_END_NOT_MONTH_END",
    "FISCAL_PERIOD_TOO_LONG",
    "FISCAL_PERIOD_NOT_CONTIGUOUS",
    "FISCAL_PERIOD_OVERLAP",
    "FISCAL_PERIOD_CREATE_FAILED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/fiscal-periods"),
  mcp=OperationMcpBinding(
    name="gnubok_create_fiscal_period",
    title="Create Fiscal Period",
    description="Stage a new räkenskapsår. It must continue the chain: start the day after the latest year ends (or end the day before the earliest when backfilling), max 18 months, month-end end date. An open prior year does not block.",
    keywords=(
      "räkenskapsår",
      "nytt räkenskapsår",
      "skapa räkenskapsår",
      "bokföringsår",
      "nytt år",
      "brutet räkenskapsår",
    ),
    stage=OperationStage(pending_type="create_fiscal_period", title=lambda input_, _preview=None: f"Nytt räkenskapsår: {input_['name']}"),
  ),
  run=_create,
)

FISCAL_PERIODS_UPDATE = Operation(
  id="fiscal-periods.update",
  kind="write",
  scope="bookkeeping:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Rename or re-date an open fiscal year.",
    description="Sparse update of an open, unlocked räkenskapsår: name, period_start, period_end. The name can change at any time on an open year. The dates can move also when the year already holds verifikat, as long as nothing it holds is affected: every verifikat and draft stays inside the new dates, posted opening balances keep the start, and no lock, year-end work, filing or SIE hold covers the change. New dates follow the same BFL 3 kap. rules as create (18-month cap, month-end end, 1st-of-month start unless it is the earliest year, calendar year for an enskild firma), may not overlap another year and keep the chain to the neighbouring years. Idempotent. Dry-runnable.",
    use_when="A year was created with the wrong dates or name, for example a first year that starts a day after the registration date at Bolagsverket.",
    do_not_use_for="Moving verifikat between years, changing a locked or closed year (beyond correcting the earliest year start within its month), or re-dating a year whose annual report or declaration is already filed.",
    pitfalls=(
      "A re-date that would affect what the year holds answers 409 FISCAL_PERIOD_DATES_BLOCKED; details.blockers names every reason (for example entries_outside with the first and last date outside the new dates). Send only name to rename.",
      "A locked year answers 409 FISCAL_PERIOD_UPDATE_LOCKED, a closed one 409 FISCAL_PERIOD_UPDATE_CLOSED. One exception: the earliest year may move only its start within the month it starts in (to the registration day), also when closed or locked.",
      "Only the earliest year can move its start and only the latest year its end: a boundary shared with a neighbouring year answers 400 FISCAL_PERIOD_NOT_CONTIGUOUS.",
    ),
    example={"request": {"period_end": "2027-06-30"}, "response": {"data": {**_PERIOD_EXAMPLE, "period_end": "2027-06-30"}, "meta": _META}},
  ),
  input=UpdateFiscalPeriodInput,
  output=FiscalPeriodOutput,
  error_codes=(
    "PERIOD_NOT_FOUND",
    "FISCAL_PERIOD_UPDATE_CLOSED",
    "FISCAL_PERIOD_UPDATE_LOCKED",
    "FISCAL_PERIOD_DATES_BLOCKED",
    "FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR",
    "FISCAL_PERIOD_START_NOT_FIRST_OF_MONTH",
    "FISCAL_PERIOD_END_NOT_MONTH_END",
    "FISCAL_PERIOD_TOO_LONG",
    "FISCAL_PERIOD_NOT_CONTIGUOUS",
    "FISCAL_PERIOD_OVERLAP",
    "FISCAL_PERIOD_UPDATE_FAILED",
  ),
  http=OperationHttpBinding(method="PATCH", path="/api/v1/companies/:companyId/fiscal-periods/:id", path_params={"id": "fiscal_period_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_update_fiscal_period",
    title="Update Fiscal Period",
    description="Stage a rename or re-date of an open, unlocked räkenskapsår. Dates may move while every verifikat stays inside them; the name can always change.",
    keywords=(
      "ändra räkenskapsår",
      "byt namn räkenskapsår",
      "förläng räkenskapsår",
      "förkorta räkenskapsår",
    ),
    stage=OperationStage(pending_type="update_fiscal_period", title=fixed_title("Ändra räkenskapsår")),
  ),
  run=_update,
)

FISCAL_PERIODS_UNLOCK = Operation(
  id="fiscal-periods.unlock",
  kind="write",
  scope="bookkeeping:write",
  risk="high",
  reversible=True,
  docs=OperationDocs(
    summary="Unlock a locked (not closed) fiscal year.",
    description="Clears locked_at so the year accepts postings again, and writes the unlock to the audit log (BFNAR 2013:2 behandlingshistorik). A closed year is never unlocked: past a close, corrections go into an open year as storno. Re-lock with POST /fiscal-periods/{id}/lock after the correction. Idempotent. Dry-runnable.",
    use_when="The user asked to correct something in a locked year, or a year-end must run on a year that was locked beforehand.",
    do_not_use_for="Getting a booking past a lock without the user asking for that correction, or reopening a closed year (a year marked closed in a previous system: POST /fiscal-periods/{id}/reopen-external).",
    pitfalls=(
      "A closed year answers 409 PERIOD_UNLOCK_CLOSED; an unlocked one 409 PERIOD_UNLOCK_NOT_LOCKED.",
      "The company-wide lock date (bookkeeping_locked_through) is a separate lock this does not touch.",
    ),
    example={"response": {"data": _PERIOD_EXAMPLE, "meta": _META}},
  ),
  input=FiscalPeriodInput,
  output=FiscalPeriodOutput,
  error_codes=(
    "PERIOD_NOT_FOUND",
    "PERIOD_UNLOCK_CLOSED",
    "PERIOD_UNLOCK_NOT_LOCKED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/fiscal-periods/:id/unlock", path_params={"id": "fiscal_period_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_unlock_period",
    title="Unlock Fiscal Period",
    description="Stage period unlock: clears locked_at so entries can be posted again. Cannot unlock a closed period.",
    visibility="default",
    keywords=(
      "lås upp period",
      "öppna period",
    ),
    stage=OperationStage(
      pending_type="unlock_period", title=lambda _input, preview=None: f"Lås upp period: {_named_year(preview)}", preview=_unlock_preview, extras=_unlock_extras
    ),
  ),
  run=_unlock,
)

FISCAL_PERIODS_CLOSE_EXTERNAL = Operation(
  id="fiscal-periods.close-external",
  kind="write",
  scope="bookkeeping:write",
  risk="high",
  reversible=True,
  docs=OperationDocs(
    summary="Mark a migrated fiscal year as closed in the previous system (klarmarkera).",
    description="Closes and locks an imported historical räkenskapsår whose bokslut was done in the previous bookkeeping software, without a closing entry here, and writes the decision to the audit log. Only for migrated years: the year must have ended, have no closing entry in Fortknox, and hold imported verifikat, no verifikat, or balance-sheet-only verifikat with the next year's IB already posted. Unbooked bank transactions in the year block it, as for a lock. Undo with reopen-external. Idempotent. Dry-runnable.",
    use_when="After an SIE migration, the earlier years show as pending bokslut although their bokslut was done in the old system.",
    do_not_use_for="Closing a year bookkept in Fortknox: run the year-end (POST /fiscal-periods/{id}/year-end), which transfers the result and carries the balances forward.",
    pitfalls=(
      "A year bookkept here with result accounts answers 409 FISCAL_PERIOD_CLOSE_EXTERNAL_NATIVE_BOOKKEEPING: run the year-end instead.",
      "A running year answers 409 FISCAL_PERIOD_CLOSE_EXTERNAL_NOT_ENDED.",
      "Unbooked bank transactions answer 400 PERIOD_HAS_UNBOOKED_TRANSACTIONS with the count in details.reason.",
      "A year that an SIE import, or its undo, still holds answers 409 PERIOD_HAS_UNFINISHED_SIE_IMPORT: resume or undo the import first.",
    ),
    example={
      "response": {
        "data": {
          **_PERIOD_EXAMPLE,
          "name": "Räkenskapsår 2024",
          "period_start": "2024-01-01",
          "period_end": "2024-12-31",
          "is_closed": True,
          "closed_at": "2026-09-25T09:00:00Z",
          "closed_externally": True,
          "locked_at": "2026-09-25T09:00:00Z",
        },
        "meta": _META,
      }
    },
  ),
  input=FiscalPeriodInput,
  output=FiscalPeriodOutput,
  error_codes=(
    "PERIOD_NOT_FOUND",
    "FISCAL_PERIOD_CLOSE_EXTERNAL_ALREADY_CLOSED",
    "FISCAL_PERIOD_CLOSE_EXTERNAL_HAS_CLOSING_ENTRY",
    "FISCAL_PERIOD_CLOSE_EXTERNAL_NOT_ENDED",
    "FISCAL_PERIOD_CLOSE_EXTERNAL_NATIVE_BOOKKEEPING",
    "FISCAL_PERIOD_CLOSE_EXTERNAL_CHECK_FAILED",
    "PERIOD_HAS_UNBOOKED_TRANSACTIONS",
    "PERIOD_HAS_UNFINISHED_SIE_IMPORT",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/fiscal-periods/:id/close-external", path_params={"id": "fiscal_period_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_close_fiscal_period_external",
    title="Mark Fiscal Period Closed Externally",
    description="Stage klarmarkera: mark a migrated räkenskapsår as closed in the previous system (closes and locks it, no closing entry here). Only for imported years that have ended; a year bookkept here needs gnubok_run_year_end.",
    keywords=(
      "klarmarkera",
      "avslutat i tidigare program",
      "stäng importerat år",
      "migrerat räkenskapsår",
    ),
    stage=OperationStage(pending_type="close_fiscal_period_external", title=fixed_title("Klarmarkera räkenskapsår")),
  ),
  run=_close_external,
)

FISCAL_PERIODS_REOPEN_EXTERNAL = Operation(
  id="fiscal-periods.reopen-external",
  kind="write",
  scope="bookkeeping:write",
  risk="high",
  reversible=True,
  docs=OperationDocs(
    summary="Undo klarmarkera: reopen a year marked closed in the previous system.",
    description="Reopens and unlocks a räkenskapsår that close-external closed, and writes the decision to the audit log. Only while that close is still the klarmarkera one: a year closed by a year-end run in Fortknox is never reopened. Typical need: the prior-year SIE file was wrong and must be replaced. Idempotent. Dry-runnable.",
    use_when="A year was marked closed in the previous system by mistake, or its imported contents must be replaced.",
    do_not_use_for="Reopening a year closed by a year-end here (not possible), or unlocking a locked year (POST /fiscal-periods/{id}/unlock).",
    pitfalls=(
      "An open year answers 409 PERIOD_REOPEN_NOT_CLOSED.",
      "A year closed by a year-end run here answers 409 PERIOD_REOPEN_NOT_EXTERNAL.",
      "The lock is cleared too: lock or klarmarkera the year again once the correction is done.",
    ),
    example={"response": {"data": {**_PERIOD_EXAMPLE, "name": "Räkenskapsår 2024", "period_start": "2024-01-01", "period_end": "2024-12-31"}, "meta": _META}},
  ),
  input=FiscalPeriodInput,
  output=FiscalPeriodOutput,
  error_codes=(
    "PERIOD_NOT_FOUND",
    "PERIOD_REOPEN_NOT_CLOSED",
    "PERIOD_REOPEN_NOT_EXTERNAL",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/fiscal-periods/:id/reopen-external", path_params={"id": "fiscal_period_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_reopen_fiscal_period_external",
    title="Reopen Externally Closed Fiscal Period",
    description="Stage undoing klarmarkera: reopen and unlock a räkenskapsår that was marked closed in the previous system. Refused for a year closed by a year-end run in Fortknox.",
    keywords=(
      "ångra klarmarkera",
      "öppna räkenskapsår",
      "återöppna importerat år",
    ),
    stage=OperationStage(pending_type="reopen_fiscal_period_external", title=fixed_title("Öppna klarmarkerat räkenskapsår")),
  ),
  run=_reopen_external,
)

FISCAL_PERIODS_DELETE = Operation(
  id="fiscal-periods.delete",
  kind="write",
  scope="bookkeeping:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Remove an empty first fiscal year.",
    description="Removes the company's earliest räkenskapsår when it holds nothing: no verifikat or draft of any status, no issued voucher number, no SIE import or other record pointing at it, not closed, locked, behind the lock date or filed. The next year becomes the first year, so its start may then move to the registration day (PATCH, 18-month cap). The removal is written to the audit log. Dry-runnable.",
    use_when="An empty year lies before the company existed (seeded by an older onboarding) and keeps the real first year from starting on the registration day.",
    do_not_use_for="Removing a year that holds verifikat (correct them, or reset the year first), a year after the first, or merging two years.",
    pitfalls=(
      "Any reason answers 409 FISCAL_PERIOD_DELETE_BLOCKED; details.blockers names each (has_entries, not_first_year, only_year, period_locked, linked_records, ...).",
    ),
    example={"response": {"data": _PERIOD_EXAMPLE, "meta": _META}},
  ),
  input=FiscalPeriodInput,
  output=FiscalPeriodOutput,
  error_codes=(
    "PERIOD_NOT_FOUND",
    "FISCAL_PERIOD_DELETE_BLOCKED",
  ),
  http=OperationHttpBinding(method="DELETE", path="/api/v1/companies/:companyId/fiscal-periods/:id", path_params={"id": "fiscal_period_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_delete_fiscal_period",
    title="Delete Empty Fiscal Period",
    description="Stage removal of an empty first räkenskapsår (no verifikat, drafts, voucher numbers or linked records), e.g. one seeded before the company existed. The next year becomes the first and may then start on the registration day.",
    keywords=(
      "ta bort räkenskapsår",
      "radera räkenskapsår",
      "tomt räkenskapsår",
      "första räkenskapsåret",
    ),
    destructive_hint=True,
    stage=OperationStage(pending_type="delete_fiscal_period", title=lambda _input, preview=None: f"Ta bort tomt räkenskapsår: {_named_year(preview)}"),
  ),
  run=_delete,
)


FISCAL_PERIOD_OPERATIONS: tuple[Operation, ...] = (
  FISCAL_PERIODS_CREATE,
  FISCAL_PERIODS_UPDATE,
  FISCAL_PERIODS_UNLOCK,
  FISCAL_PERIODS_CLOSE_EXTERNAL,
  FISCAL_PERIODS_REOPEN_EXTERNAL,
  FISCAL_PERIODS_DELETE,
)
