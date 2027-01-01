# ruff: noqa: E501 (the operations' prose, verbatim)
"""Momsredovisning (VAT settlement) operations (port of src/lib/operations/vat-settlement.ts): read the proposed verifikat that clears a VAT
period's 26xx accounts to 2650/1650, and book exactly that proposal. The rules live in api.reports.vat_settlement_booking, over the proposal
builder the dashboard uses (api.reports.vat_settlement).

The dashboard books the proposal through the journal entry form, where the user may edit the lines first. The API books the server's
proposal as is; an integrator who needs other lines posts an ordinary verifikat.
"""

from typing import Annotated, Any, Literal

from pydantic import Field

from api.common.api_schemas.periods import VatFilingPeriodSchema
from api.common.zod import OMIT, ZBool, ZNumber, ZodModel, ZString, regex, uuid
from api.operations.books import books_outcome
from api.operations.types import Fields, Operation, OperationContext, OperationDocs, OperationHttpBinding, OperationMcpBinding, OperationOutcome, OperationStage
from api.reports import vat_settlement_booking
from api.reports.period_dates import format_period_label

type _Uuid = Annotated[ZString, uuid()]
type _PeriodType = Literal["monthly", "quarterly", "yearly"]


class VatPeriodInput(VatFilingPeriodSchema):
  """VatPeriodInputSchema: a momsperiod as the query of the proposal, the booking and the eSKD file take it."""

  period_type: _PeriodType = Field(description="The momsperiod length.")
  fiscal_period_id: _Uuid = Field(OMIT, description="Yearly (helårsmoms) only: the räkenskapsår whose bounds the period takes, for a broken fiscal year.")


class BookVatSettlementInput(VatPeriodInput):
  expected_fingerprint: Annotated[ZString, regex(r"^[0-9a-f]{64}$")] = Field(
    OMIT, description="fingerprint from the proposal you reviewed. The booking is refused if the proposal changed since."
  )


class SettledPeriodOutput(ZodModel):
  type: _PeriodType
  year: ZNumber
  period: ZNumber
  start: ZString
  end: ZString


class ProposalLineOutput(ZodModel):
  account_number: ZString = Field(description="BAS account, as a string.")
  debit_amount: ZNumber
  credit_amount: ZNumber
  line_description: ZString = OMIT


class LateSettlementOutput(ZodModel):
  cleared: ZNumber = Field(description="The VAT balances it clears, net (positive = att betala).")
  net: ZNumber = Field(description="What it moves to 2650/1650 or straight to the skattekonto (positive = att betala).")
  via: Literal["net_account", "tax_account"]


class ExistingSettlementOutput(ZodModel):
  journal_entry_id: _Uuid = Field(description="The settlement verifikat.")
  status: ZString
  entry_date: ZString
  source_type: ZString | None
  voucher_series: ZString | None
  voucher_number: ZNumber | None
  late_settlement: LateSettlementOutput = Field(
    OMIT,
    description="Set on a momsredovisning dated after the period that settles it: it clears exactly the period's VAT balances and moves the filed net.",
  )


class VatSettlementProposalOutput(ZodModel):
  period: SettledPeriodOutput
  period_label: ZString
  entry_date: ZString
  entry_date_reason: Literal["period_closed", "period_locked", "company_lock_date"] | None = Field(
    description="Why entry_date is not the period's last day: that day is in a closed or locked fiscal year, or on or before the company lock date. Null when it is."
  )
  description: ZString
  lines: list[ProposalLineOutput]
  filed_net: ZNumber = Field(description="Ruta 49 as filed, whole kronor; positive = att betala.")
  rounding_amount: ZNumber = Field(description="Signed öre gap balanced on 3740 (positive = credited).")
  is_empty: ZBool
  partly_settled: ZBool = Field(
    description="True when the settlements already posted for the period no longer clear its VAT exactly (only part of it, or an account past the balance a later credit note left): lines are then what is left, not the whole period."
  )
  existing_entries: list[ExistingSettlementOutput]
  booking_status: Literal["booked", "draft", "none"]
  fingerprint: ZString


class BookedVatSettlementOutput(ZodModel):
  journal_entry_id: _Uuid
  voucher_series: ZString | None
  voucher_number: ZNumber | None
  entry_date: ZString
  period_label: ZString
  filed_net: ZNumber
  rounding_amount: ZNumber


def _public(proposal: Any) -> Fields:
  """Qualified ids on the machine doors: the dashboard's proposal names the verifikat `id`."""
  entries = [{"journal_entry_id": entry["id"], **{key: value for key, value in entry.items() if key != "id"}} for entry in proposal["existing_entries"]]
  return {**proposal, "existing_entries": entries}


async def _proposal(ctx: OperationContext, input_: Any, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(await vat_settlement_booking.get_vat_settlement_proposal(ctx, input_), _public)


async def _book(ctx: OperationContext, input_: Any, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(await vat_settlement_booking.book_vat_settlement(ctx, input_, dry_run=dry_run))


def _book_title(input_: Fields, _preview: Fields | None = None) -> str:
  return f"Bokför momsredovisning {format_period_label(input_['period_type'], int(input_['year']), int(input_['period']))}"


def _pin_proposal(input_: Fields, preview: Fields) -> Fields:
  """The approver saw these lines: the commit must book the same ones."""
  fingerprint = preview.get("fingerprint")
  return {**input_, "expected_fingerprint": fingerprint} if isinstance(fingerprint, str) else input_


_META = {"request_id": "req_…", "api_version": "2026-05-12"}

_EXAMPLE_LINES: list[Fields] = [
  {"account_number": "2611", "credit_amount": 0, "debit_amount": 25000},
  {"account_number": "2641", "credit_amount": 6250.4, "debit_amount": 0},
  {"account_number": "2650", "credit_amount": 18749, "debit_amount": 0, "line_description": "Moms att betala"},
  {"account_number": "3740", "credit_amount": 0.6, "debit_amount": 0, "line_description": "Öres- och kronutjämning"},
]

REPORTS_VAT_SETTLEMENT_PROPOSAL = Operation(
  id="reports.vat-settlement-proposal",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="The proposed momsredovisning verifikat for a VAT period: clear 26xx to 2650 or 1650.",
    description="Builds the settlement entry for a momsperiod from the same ledger totals as the momsdeklaration: every output VAT account (261x-263x, reverse charge and import included) debited and every input VAT account (264x) credited by its period balance at exact öre, the net to 2650 (att betala, credit) or 1650 (att återfå, debit) at the whole-krona amount the declaration is filed with (ruta 49), and the öre gap on 3740. Dated the period's last day, or the first open day after it when that day is closed or locked (entry_date_reason says why). existing_entries lists the settlements already booked or drafted for the period: dated inside it (tagged vat_settlement or recognised by shape) unless it clears exactly the previous period's balances instead, or dated after it and clearing exactly this period's balances (late_settlement set); booking_status sums them up. Every posted one is listed, since each gates booking. When the posted ones no longer clear the period's VAT exactly (a settlement that came with an import mid-period, a verifikat added after the period was settled, a credit note that lowered an account after they cleared it), partly_settled is true and lines hold only what is left on the accounts (what they cleared past an account's balance, a krona or more, is taken back when no other balance stands on that side of it), with the net less what they already moved, on 2650, debit or credit; a claim they put on 1650 that 1650 still holds exactly moves to 2650 with it, so the period's later charges, refunds and corrections all land on 2650. fingerprint identifies these exact lines. Read-only.",
    use_when="Before booking the VAT for a period (POST /vat/settlement), to review what will be posted.",
    do_not_use_for="The declaration rutor themselves (GET /reports/vat-declaration) or paying the VAT (the skattekonto payment is booked separately).",
    pitfalls=(
      "booking_status booked means a posted settlement exists: booking again is refused; reverse every posted one in existing_entries first if the period must be re-booked.",
      "is_empty true means the period has no VAT to clear and its posted settlements left nothing on the accounts.",
      "lines clear the WHOLE period, also when booking_status is booked and the period is settled in full. Only with partly_settled true are they what is left after the settlements already posted: booking is still refused then (booking_status booked), so the rest is posted as an ordinary verifikat, or every posted settlement in existing_entries is reversed and the period booked whole.",
      "An ordinary verifikat stays out of the declaration rutor as a momsredovisning only when it has a 2650 or 1650 line (or is a pure 26xx movement against 1630): two 26xx accounts against each other count as VAT of the period.",
      "An existing_entries row recognised by shape can be a correction, not a momsredovisning (e.g. output VAT moved to 1650 next to a sales correction): once the user confirms, it is marked as one on the Moms page or with gnubok_mark_not_momsredovisning; the rutor then read it and it no longer counts as a momsredovisning.",
    ),
    example={
      "request": {"period": 1, "period_type": "quarterly", "year": 2026},
      "response": {
        "data": {
          "booking_status": "none",
          "description": "Momsredovisning Kvartal 1 2026",
          "entry_date": "2026-03-31",
          "entry_date_reason": None,
          "existing_entries": [],
          "filed_net": 18749,
          "fingerprint": "3f9a…",
          "is_empty": False,
          "lines": _EXAMPLE_LINES,
          "partly_settled": False,
          "period": {"end": "2026-03-31", "period": 1, "start": "2026-01-01", "type": "quarterly", "year": 2026},
          "period_label": "Kvartal 1 2026",
          "rounding_amount": 0.6,
        },
        "meta": _META,
      },
    },
  ),
  input=VatPeriodInput,
  output=VatSettlementProposalOutput,
  error_codes=(
    "FISCAL_PERIOD_NOT_FOUND",
    "VAT_REPORT_FISCAL_YEAR_NOT_FOUND",
    "VAT_REPORT_GENERATION_FAILED",
  ),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/reports/vat-declaration/settlement-proposal"),
  mcp=OperationMcpBinding(
    name="gnubok_get_vat_settlement_proposal",
    title="VAT Settlement Proposal (Momsredovisning)",
    description="The momsredovisning verifikat a VAT period needs: 26xx cleared to 2650 (att betala) or 1650 (att återfå) at the filed whole-krona amount, öre gap on 3740, plus any settlement already booked. Book it with gnubok_book_vat_settlement.",
    keywords=(
      "momsredovisning",
      "momsomföring",
      "bokför moms",
      "momsavräkning",
      "2650",
      "nollställ momskonton",
    ),
  ),
  run=_proposal,
)

VAT_BOOK_SETTLEMENT = Operation(
  id="vat.book-settlement",
  kind="write",
  scope="bookkeeping:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Book the momsredovisning verifikat for a VAT period, exactly as the proposal gives it.",
    description="Posts the settlement proposal of GET /reports/vat-declaration/settlement-proposal as a verifikat (source_type vat_settlement) through the bookkeeping engine: 26xx cleared, the net on 2650 or 1650 at the filed whole-krona amount, the öre gap on 3740, dated the proposal's entry_date (the period's last day, or the first open day after it). The lines are the server's, never the caller's. Refused when a settlement is already posted for the period (also one dated after it that clears exactly its balances), when there is nothing to clear, when expected_fingerprint no longer matches, or when the date is locked. The declaration projection excludes vat_settlement entries, so the momsdeklaration does not change. Idempotent. Dry-runnable: the dry run previews the verifikat and writes nothing.",
    use_when="The VAT period is reviewed (and usually filed) and the 26xx accounts should be cleared to the skattekonto liability.",
    do_not_use_for="Filing the momsdeklaration with Skatteverket (the eSKD file or the Skatteverket connection), booking the payment to the skattekonto, or custom settlement lines (post an ordinary verifikat with POST /journal-entries).",
    pitfalls=(
      "A posted settlement in the period answers 409 VAT_SETTLEMENT_ALREADY_BOOKED with details.journal_entry_id and, when the refusal read them, details.posted_settlements (every posted one, each gates): reverse them all first if the period must be re-booked. When such a verifikat is a correction the shapes caught, not a momsredovisning, and the user confirms it, mark it as one instead (the Moms page, or gnubok_mark_not_momsredovisning).",
      "Pass expected_fingerprint from the proposal you reviewed: if the ledger changed since, 409 VAT_SETTLEMENT_PROPOSAL_CHANGED instead of booking different lines.",
      "A locked or closed period, or a date on or before the company lock date, answers 400 PERIOD_LOCKED; no voucher number is spent.",
      "A posted verifikat is permanent: undo it with storno (POST /journal-entries/{id}/reverse), never by editing.",
    ),
    example={
      "request": {"expected_fingerprint": "3f9a…", "period": 1, "period_type": "quarterly", "year": 2026},
      "response": {
        "data": {
          "entry_date": "2026-03-31",
          "filed_net": 18749,
          "journal_entry_id": "9a0b…",
          "period_label": "Kvartal 1 2026",
          "rounding_amount": 0.6,
          "voucher_number": 57,
          "voucher_series": "A",
        },
        "meta": _META,
      },
    },
  ),
  input=BookVatSettlementInput,
  output=BookedVatSettlementOutput,
  error_codes=(
    "FISCAL_PERIOD_NOT_FOUND",
    "VAT_SETTLEMENT_ALREADY_BOOKED",
    "VAT_SETTLEMENT_EMPTY",
    "VAT_SETTLEMENT_PROPOSAL_CHANGED",
    "PERIOD_LOCKED",
    "VAT_SETTLEMENT_NO_FISCAL_PERIOD",
    "VAT_SETTLEMENT_FAILED",
    "VAT_REPORT_FISCAL_YEAR_NOT_FOUND",
    "VAT_REPORT_GENERATION_FAILED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/vat/settlement"),
  mcp=OperationMcpBinding(
    name="gnubok_book_vat_settlement",
    title="Book VAT Settlement (Momsredovisning)",
    description="Stage the momsredovisning verifikat for a VAT period: 26xx cleared to 2650/1650 at the filed amount, öre gap on 3740, exactly as gnubok_get_vat_settlement_proposal shows. Refused if already booked, empty or locked. Approval books it.",
    keywords=(
      "bokför moms",
      "momsredovisning",
      "momsomföring",
      "momsavräkning",
      "nollställ momskonton",
      "2650",
    ),
    stage=OperationStage(pending_type="book_vat_settlement", title=_book_title, pin_params=_pin_proposal),
  ),
  run=_book,
)

VAT_SETTLEMENT_OPERATIONS: tuple[Operation, ...] = (REPORTS_VAT_SETTLEMENT_PROPOSAL, VAT_BOOK_SETTLEMENT)
