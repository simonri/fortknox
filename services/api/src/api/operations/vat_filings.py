# ruff: noqa: E501 (the operations' prose, verbatim)
"""The momsdeklaration filing record for agents (port of src/lib/operations/vat-filings.ts): which VAT periods the company has on record as
filed, marking a period filed after a filing made outside the Skatteverket connection, and undoing a manual mark. Thin wrappers over
api.vat.filing_record_store, the store the dashboard routes and the v1 endpoints use, so the rules are the same on every door: a
Skatteverket-confirmed filing is never relabelled by a mark, and unmarking one is refused.

MCP only. The v1 doors are the hand-written /reports/vat-declaration/filings route (operation names vat_filings.*, outside the SIE read
lease), and binding these operations to that path would change its public contract: the list answers a bare array there, and an operation's
MCP output must be an object; the DELETE takes its period in the query string, which the operation v1 door does not read. Both doors
validate with the same schemas and run the same store functions, dry runs included.

Every cadence goes through the same path. A yearly (helårsmoms) period is the räkenskapsår, named by the calendar year it ends in with
period 1; the store places it from the company's fiscal-year settings.

books_lock_offer is the offer the tools that record or report a filing pass on to the agent (the mark here, and the submit and status tools
of the MCP server): lock the books through the period's last day.
"""

from typing import Annotated, Literal, TypedDict
from uuid import UUID

from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.api_schemas.periods import MarkVatFilingSchema, VatFilingPeriodSchema
from api.common.zod import ZBool, ZInt, ZodModel, ZString, uuid
from api.operations.company_settings import SETTINGS_UPDATE_BOOKKEEPING_LOCK
from api.operations.types import (
  Fields,
  NoInput,
  Operation,
  OperationContext,
  OperationDocs,
  OperationMcpBinding,
  OperationOutcome,
  OperationStage,
  OperationStageExtras,
)
from api.reports.period_dates import format_period_label
from api.vat import filing_record_store
from api.vat.filed_period_changes import list_vat_filings_with_changes
from api.vat.filed_period_lock import read_filed_period_lock
from api.vat.schemas import VatFilingChange

type _Uuid = Annotated[ZString, uuid()]


class VatFilingRecordOutput(ZodModel):
  deadline_id: _Uuid = Field(description="The completed moms deadline that carries the record.")
  period_type: Literal["monthly", "quarterly", "yearly"]
  year: ZInt = Field(description="Calendar year of the period; for yearly, the year the räkenskapsår ends.")
  period: ZInt = Field(description="1-12 monthly, 1-4 quarterly, 1 yearly.")
  tax_period: ZString = Field(description="The deadline label: YYYY-MM, YYYY-QN, or YYYY / YYYY-1/YYYY for a räkenskapsår.")
  period_start: ZString = Field(description="First day of the declared period.")
  period_end: ZString = Field(description="Last day of the declared period.")
  filed_on: ZString = Field(description="Swedish calendar date the declaration was filed.")
  source: Literal["skatteverket", "manual"] = Field(description="skatteverket: confirmed by a kvittens through the connection.")
  reference: ZString | None = Field(description="Skatteverket's reference typed at manual marking, if any.")


class ListedVatFilingOutput(VatFilingRecordOutput):
  changed_after_filing: VatFilingChange | None = Field(
    description="What moved in the declared period since it was filed, per ruta and verifikat; null when the books still read as filed."
  )


class VatFilingsOutput(ZodModel):
  filings: list[ListedVatFilingOutput]


class MarkedVatFilingOutput(VatFilingRecordOutput):
  created: ZBool = Field(description="True when the company had no deadline row for the period and one was created.")
  changed: ZBool = Field(description="False when the period was already confirmed at Skatteverket and left unchanged.")


class UnmarkedVatFilingOutput(ZodModel):
  deadline_id: _Uuid
  unmarked: Literal[True]


class LockOffer(TypedDict):
  """What the lock offer rests on. The mark's dry run carries it in its preview, so the names are the preview's."""

  through: str
  """The day to lock through: the filed period's last day, still open for writes."""
  open_year_end: str | None
  """The last day of the newest räkenskapsår that ends on or before it and is not closed yet, whose bokslut the lock would stop."""


type LockOfferMoment = Literal["filed", "once_filed", "once_approved"]
"""When the agent asks: the filing is a fact now, or will be once something else has happened."""

_LOCK_OFFER_MOMENT: dict[LockOfferMoment, str] = {
  "filed": "The declaration is filed: ask the user whether",
  "once_filed": "Once the declaration is filed, ask the user whether",
  "once_approved": "Once this is approved the period is on record as filed: then ask the user whether",
}


async def _read_lock_offer(session: AsyncSession, company_id: UUID, period_end: str) -> LockOffer | None:
  """None when there is no offer to make: the period's last day is already shut for writes, or how the books stand on it could not be read
  (api.vat.filed_period_lock has the rule)."""
  lock = await read_filed_period_lock(session, company_id, period_end)
  if lock is None or lock["state"] != "open":
    return None
  return {"through": lock["lock_through"], "open_year_end": lock["open_year_end"]}


def _lock_offer_hint(offer: LockOffer, moment: LockOfferMoment) -> Fields:
  """The follow-up an agent is handed where a momsdeklaration is filed: ask the person whether to lock the books through the period's last
  day, and stage the existing lock (settings.update-bookkeeping-lock: staged, high risk, approved by the person as ever) only on a yes.
  Filing freezes nothing, so this is what keeps the filed period as it was declared."""
  mcp = SETTINGS_UPDATE_BOOKKEEPING_LOCK.mcp
  assert mcp is not None
  through, open_year_end = offer["through"], offer["open_year_end"]
  open_year = (
    f" Say too that the räkenskapsår ending {open_year_end} is not closed, so its bokslut cannot be booked until the lock date is moved back."
    if open_year_end
    else ""
  )
  return {
    "description": f"Filing locks nothing, and the books are open through the period's last day. {_LOCK_OFFER_MOMENT[moment]} to lock the books through {through}, after which verifikat dated on or before it can no longer be created or changed (the lock date is moved back under Inställningar > Bokföring).{open_year} Only on a yes, stage {mcp.name}; it is high risk and the user approves it.",
    "tool": mcp.name,
    "args": {"bookkeeping_locked_through": through},
  }


async def books_lock_offer(session: AsyncSession, company_id: UUID, period_end: str, moment: LockOfferMoment) -> Fields | None:
  """booksLockOffer: the lock offer as the `next` hint of an MCP tool that reports a filing, None when there is none to make."""
  offer = await _read_lock_offer(session, company_id, period_end)
  return _lock_offer_hint(offer, moment) if offer else None


def _store_period(input_: Fields) -> Fields:
  return {"periodType": input_["period_type"], "year": input_["year"], "period": input_["period"]}


def _stage_label(input_: Fields) -> str:
  return format_period_label(input_["period_type"], int(input_["year"]), int(input_["period"]))


def _mark_extras(_input: Fields, preview: Fields) -> OperationStageExtras:
  offer = preview.get("lock_offer")
  return {"next": _lock_offer_hint(offer, "once_approved")} if offer else {}


async def _list(ctx: OperationContext, _input: Fields, *, dry_run: bool) -> OperationOutcome:
  return OperationOutcome(ok=True, data={"filings": await list_vat_filings_with_changes(ctx.session, ctx.company_id)})


async def _mark(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  filing = {**_store_period(input_), "filedOn": input_["filed_on"]}
  # An omitted reference keeps the stored one; null clears it.
  if "reference" in input_:
    filing["reference"] = input_["reference"]
  if dry_run:
    preview = await filing_record_store.preview_mark_vat_period_filed(ctx.session, ctx.company_id, filing)
    if not preview["ok"]:
      return OperationOutcome(ok=False, code=preview["code"])
    # Marking locks nothing: while the period's last day is open for writes the preview says what a lock through it would rest on.
    lock_offer = await _read_lock_offer(ctx.session, ctx.company_id, preview["would_mark"]["period_end"])
    shown = {**{key: preview[key] for key in ("would_mark", "effect", "current")}, "lock_offer": lock_offer}
    return OperationOutcome(ok=True, dry_run=True, preview=shown)
  result = await filing_record_store.mark_vat_period_filed(ctx.session, ctx.company_id, {**filing, "userId": ctx.user_id})
  if not result["ok"]:
    return OperationOutcome(ok=False, code=result["code"])
  data = {**result["record"], "created": result["created"], "changed": result["changed"]}
  return OperationOutcome(ok=True, data=data, created=result["created"])


async def _unmark(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  period = _store_period(input_)
  if dry_run:
    preview = await filing_record_store.preview_unmark_vat_period_filed(ctx.session, ctx.company_id, period)
    if not preview["ok"]:
      return OperationOutcome(ok=False, code=preview["code"])
    return OperationOutcome(ok=True, dry_run=True, preview={key: preview[key] for key in ("would_unmark", "current")})
  result = await filing_record_store.unmark_vat_period_filed(ctx.session, ctx.company_id, period)
  if not result["ok"]:
    return OperationOutcome(ok=False, code=result["code"])
  return OperationOutcome(ok=True, data={"deadline_id": result["deadline_id"], "unmarked": True})


_META = {"request_id": "req_…", "api_version": "2026-05-12"}

_EXAMPLE_RECORD: Fields = {
  "deadline_id": "11111111-1111-4111-8111-111111111111",
  "filed_on": "2026-08-20",
  "period": 1,
  "period_end": "2026-06-30",
  "period_start": "2025-07-01",
  "period_type": "yearly",
  "reference": None,
  "source": "manual",
  "tax_period": "2025/2026",
  "year": 2026,
}

VAT_FILINGS_LIST = Operation(
  id="vat-filings.list",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="List the VAT periods the company has on record as filed.",
    description="Every momsdeklaration period (monthly, quarterly or yearly) the company has on record as filed, newest first, with the dates each period covers. source is skatteverket when a Skatteverket kvittens confirmed the filing through the connection, manual when a person or an agent recorded it. Local state, not a Skatteverket read.",
    use_when="Deciding which VAT period to prepare next, or checking whether a period was already filed before recomputing or submitting it.",
    do_not_use_for="What Skatteverket actually has on file (gnubok_vat_declaration_status) or the declaration figures (gnubok_get_vat_report).",
    pitfalls=(
      "An empty list means nothing is recorded, not that nothing was filed: a declaration filed by hand on skatteverket.se is only on record once it is marked (gnubok_mark_vat_period_filed).",
      "A yearly period is the räkenskapsår: year is the year it ends in, tax_period is 2025/2026 for a broken fiscal year.",
      "changed_after_filing is not null when verifikat posted, corrected or re-dated after the filing moved the declared period: that change does not reach Skatteverket by itself.",
    ),
    example={"response": {"data": {"filings": [{**_EXAMPLE_RECORD, "changed_after_filing": None}]}, "meta": _META}},
  ),
  input=NoInput,
  output=VatFilingsOutput,
  mcp=OperationMcpBinding(
    name="gnubok_list_vat_filings",
    title="List Filed VAT Periods",
    description="Which momsdeklaration periods (monthly, quarterly, helårsmoms) are on record as filed, via a Skatteverket kvittens or marked by hand, with the dates each covers. Local record, not a Skatteverket read.",
    keywords=(
      "inlämnad",
      "inlämnade momsdeklarationer",
      "momsperiod",
      "helårsmoms",
      "deklarerad",
      "kvittens",
    ),
  ),
  run=_list,
)

VAT_FILINGS_MARK = Operation(
  id="vat-filings.mark",
  kind="write",
  scope="bookkeeping:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Record that a VAT period was filed outside the Skatteverket connection.",
    description="Marks a momsdeklaration period (monthly, quarterly or yearly) as filed on filed_on, optionally with Skatteverket's reference. Completes the period's moms deadline with status submitted, creating it when the company has none. Nothing is sent to Skatteverket. Marking a marked period updates its date and reference; a period confirmed at Skatteverket is left unchanged.",
    use_when="The declaration was filed on skatteverket.se by hand, by an ombud or from another system, and the books should know the period is done.",
    do_not_use_for="Filing the declaration itself: that is the BankID-signed flow (gnubok_vat_declaration_submit).",
    pitfalls=(
      "The period must have ended, and filed_on must fall after its last day and no later than today: otherwise VAT_FILING_PERIOD_NOT_ENDED, VAT_FILING_DATE_BEFORE_PERIOD_END or VAT_FILING_DATE_IN_FUTURE.",
      "Yearly: year is the year the räkenskapsår ends in and period is 1; a broken fiscal year ends in its own month, not December.",
      "Omitting reference keeps a stored one; null clears it.",
      "Marking locks nothing. While verifikat can still be posted on the period's last day the preview carries lock_offer (the day to lock through, and open_year_end when a räkenskapsår that is not closed ends on or before it) and the staged answer offers the lock in next.",
    ),
    example={
      "request": {"filed_on": "2026-08-20", "period": 1, "period_type": "yearly", "reference": "ABC123", "year": 2026},
      "response": {"data": {**_EXAMPLE_RECORD, "changed": True, "created": False, "reference": "ABC123"}, "meta": _META},
    },
  ),
  input=MarkVatFilingSchema,
  output=MarkedVatFilingOutput,
  error_codes=(
    "VAT_FILING_PERIOD_NOT_ENDED",
    "VAT_FILING_DATE_BEFORE_PERIOD_END",
    "VAT_FILING_DATE_IN_FUTURE",
    "CONFLICT",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_mark_vat_period_filed",
    title="Mark VAT Period Filed",
    description="Stage recording that a momsdeklaration period (monthly, quarterly or helårsmoms) was filed outside the Skatteverket connection, with the filing date and Skatteverket's reference. Sends nothing to Skatteverket. Approval records it.",
    keywords=(
      "markera som inlämnad",
      "inlämnad",
      "momsdeklaration inlämnad",
      "helårsmoms",
      "kvittensnummer",
      "deklarerat",
    ),
    stage=OperationStage(
      pending_type="mark_vat_period_filed",
      title=lambda input_, _preview=None: f"Markera momsdeklaration {_stage_label(input_)} som inlämnad",
      extras=_mark_extras,
    ),
  ),
  run=_mark,
)

VAT_FILINGS_UNMARK = Operation(
  id="vat-filings.unmark",
  kind="write",
  scope="bookkeeping:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Undo a manual \"filed\" mark on a VAT period.",
    description="Puts the period's moms deadline back to pending and removes the stored reference. Refused for a period confirmed at Skatteverket through the connection (VAT_FILING_CONFIRMED_BY_SKATTEVERKET) and for a period with no filing record (VAT_FILING_NOT_FOUND).",
    use_when="A period was marked as filed by mistake.",
    do_not_use_for="Withdrawing or correcting a declaration at Skatteverket: that is a new declaration for the same period.",
    pitfalls=("Only manual marks can be undone; a Skatteverket kvittens is a fact this does not erase.",),
    example={
      "request": {"period": 2, "period_type": "quarterly", "year": 2026},
      "response": {"data": {"deadline_id": "11111111-1111-4111-8111-111111111111", "unmarked": True}, "meta": _META},
    },
  ),
  input=VatFilingPeriodSchema,
  output=UnmarkedVatFilingOutput,
  error_codes=(
    "VAT_FILING_NOT_FOUND",
    "VAT_FILING_CONFIRMED_BY_SKATTEVERKET",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_unmark_vat_period_filed",
    title="Unmark VAT Period Filed",
    description="Stage undoing a manual \"filed\" mark on a momsdeklaration period (monthly, quarterly or helårsmoms). Refused when Skatteverket confirmed the filing with a kvittens, or when nothing is recorded. Approval puts the period back to pending.",
    keywords=(
      "ångra inlämnad",
      "avmarkera",
      "inte inlämnad",
      "momsdeklaration",
      "helårsmoms",
    ),
    stage=OperationStage(
      pending_type="unmark_vat_period_filed", title=lambda input_, _preview=None: f"Ångra inlämnad-markering för momsdeklaration {_stage_label(input_)}"
    ),
  ),
  run=_unmark,
)

VAT_FILING_OPERATIONS: tuple[Operation, ...] = (VAT_FILINGS_LIST, VAT_FILINGS_MARK, VAT_FILINGS_UNMARK)
