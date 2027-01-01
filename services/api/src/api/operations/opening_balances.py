# ruff: noqa: E501 (the operations' prose, verbatim)
"""Ingående balanser typed in by hand, for a year with no closed prior year in Fortknox (a company that moved from another system without an
SIE file): set them once, correct them later (port of src/lib/operations/opening-balances.ts). The rules live in
api.sie.opening_balance.service, shared with the dashboard's /import/opening-balance routes.

Carrying the IB forward from a CLOSED year is a different action: POST /fiscal-periods/{id}/opening-balances and
gnubok_set_opening_balances. The spreadsheet parse step stays in the dashboard: the API takes the lines themselves.

A correction never edits the posted IB (BFL 5 kap 5 §): the old IB is stornoed and a corrected one is booked and linked. The inline
rättelse of single IB lines is journal-entries.strike-lines on the IB verifikat. Splitting an IB per project is an inline rättelse of the
IB verifikat too: api.sie.opening_balance.split_per_project.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import Field

from api.common.invariants.zod import AccountNumberSchema
from api.common.zod import OMIT, RefineCtx, ZBool, ZInt, ZMoney, ZodModel, ZString, gte, max_len, min_len, uuid, zod_refine
from api.money import round_ore
from api.operations.books import books_context
from api.operations.types import (
  Fields,
  Operation,
  OperationContext,
  OperationDocs,
  OperationHttpBinding,
  OperationMcpBinding,
  OperationOutcome,
  OperationStage,
  fixed_title,
)
from api.sie.opening_balance.service import correct_opening_balances, set_opening_balances
from api.sie.opening_balance.split_per_project import preview_opening_balance_split, split_opening_balances_per_project

type _Uuid = Annotated[ZString, uuid()]
type _SkipReason = Literal["existing_split", "foreign_currency", "line_document"]


class FiscalYearInput(ZodModel):
  fiscal_period_id: _Uuid = Field(description="The fiscal period (räkenskapsår) id the IB belongs to, from GET /fiscal-periods.")


class IbLineInput(ZodModel):
  account_number: AccountNumberSchema = Field(description='BAS balance sheet account (class 1 or 2), as a string, e.g. "1930".')
  debit_amount: Annotated[ZMoney, gte(0)] = Field(OMIT, description="Debit in SEK. Give debit_amount/credit_amount or amount, not both.")
  credit_amount: Annotated[ZMoney, gte(0)] = Field(OMIT, description="Credit in SEK.")
  amount: ZMoney = Field(OMIT, description="Signed balance in SEK instead of debit/credit: positive = debit (assets), negative = credit (liabilities, equity).")

  @zod_refine
  def _one_way_and_one_side(self) -> None:
    ctx = RefineCtx()
    has_sides = self.debit_amount is not None or self.credit_amount is not None
    if has_sides and self.amount is not None:
      ctx.add("Give either amount or debit_amount/credit_amount, not both.")
    if not has_sides and self.amount is None:
      ctx.add("Give amount or debit_amount/credit_amount.")
    if (self.debit_amount or 0) > 0 and (self.credit_amount or 0) > 0:
      ctx.add("En verifikationsrad kan inte ha både debet och kredit nollskilda.")
    ctx.done()


class SetOpeningBalancesInput(FiscalYearInput):
  lines: Annotated[list[IbLineInput], min_len(2), max_len(1000)] = Field(description="The IB per account. Zero rows are dropped; debit must equal credit.")


class CorrectOpeningBalancesInput(SetOpeningBalancesInput):
  cascade: ZBool = Field(OMIT, description="Also carry the per-account change into every later year's IB. Default false.")


class SplitPerProjectInput(FiscalYearInput):
  expected_fingerprint: Annotated[ZString, min_len(1), max_len(64)] = Field(
    OMIT, description="fingerprint from the preview you reviewed. The split is refused if it changed since."
  )


class _BookedOutput(ZodModel):
  journal_entry_id: _Uuid
  voucher_series: ZString | None
  voucher_number: ZInt | None
  fiscal_period_id: _Uuid
  lines_created: ZInt
  total_debit: ZMoney
  total_credit: ZMoney


class OpeningBalancesSetOutput(_BookedOutput):
  entry_date: ZString


class CascadePeriodOutput(ZodModel):
  fiscal_period_id: ZString
  period_name: ZString | None
  journal_entry_id: ZString
  reversed_entry_id: ZString | None


class CascadeSkippedOutput(ZodModel):
  fiscal_period_id: ZString
  period_name: ZString | None
  reason: ZString


class CascadeOutput(ZodModel):
  corrected: list[CascadePeriodOutput]
  skipped: list[CascadeSkippedOutput]
  failed: ZBool = OMIT


class OpeningBalancesCorrectedOutput(_BookedOutput):
  reversed_entry_id: _Uuid = Field(description="The old IB verifikat, now stornoed.")
  cascade: CascadeOutput = OMIT


class SplitLineOutput(ZodModel):
  debit_amount: ZMoney
  credit_amount: ZMoney
  amount: ZMoney = Field(description="Signed: debit positive.")
  dimensions: dict[ZString, ZString] = Field(description='The line\'s bag, e.g. {"6":"P1"}; {} for the untagged remainder.')
  line_description: ZString | None


class CurrentSplitLineOutput(SplitLineOutput):
  journal_entry_line_id: _Uuid


class SplitBlockedOutput(ZodModel):
  code: ZString
  message_sv: ZString
  message_en: ZString
  details: dict[ZString, Any] = OMIT


class UnresolvedDimensionOutput(ZodModel):
  sie_dim_no: ZString
  code: ZString
  reason: Literal["unknown_dimension", "resetting_dimension", "unknown_value"]
  accounts: list[ZString]


class SplitDimensionValueOutput(ZodModel):
  sie_dim_no: ZString
  code: ZString
  name: ZString
  is_active: ZBool


class SplitAccountOutput(ZodModel):
  account_number: ZString
  account_name: ZString | None
  total: ZMoney = Field(description="The account's IB, unchanged by the split.")
  status: Literal["change", "unchanged", "skipped"]
  skip_reason: _SkipReason | None = Field(
    description="existing_split: the IB already carries a different project split (e.g. from SIE #OIB) and is left alone."
  )
  current_lines: list[CurrentSplitLineOutput]
  proposed_lines: list[SplitLineOutput]


class SplitPreviewOutput(ZodModel):
  fiscal_period_id: _Uuid
  fiscal_period_name: ZString | None
  journal_entry_id: _Uuid | None = Field(description="The IB verifikat the split corrects in place.")
  voucher: ZString | None
  source: Literal["previous_year"]
  source_fiscal_period_id: _Uuid | None
  source_fiscal_period_name: ZString | None
  source_period_closed: ZBool | None = Field(description="False while the previous year is still open: its balances may still move.")
  accumulating_dimensions: list[ZString] = Field(description='SIE numbers of the dimensions whose balances carry (resets_annually = false), e.g. ["6"].')
  method: Literal["inline_rattelse"]
  accounts_to_change: ZInt
  accounts_unchanged: ZInt
  accounts_skipped: ZInt
  changed_amount_sek: ZMoney = Field(
    description="What the split moves in SEK: the largest side (debit or credit) of the lines struck or added. Priced by an API key's unattended-commit ceiling."
  )
  can_apply: ZBool
  blocked: SplitBlockedOutput | None = Field(description="Why the split cannot run now: the code the apply answers, with the Swedish message.")
  unresolved_dimensions: list[UnresolvedDimensionOutput]
  dimension_values: list[SplitDimensionValueOutput]
  accounts: list[SplitAccountOutput]
  fingerprint: ZString = Field(description="Pass as expected_fingerprint to apply exactly this split.")


class SplitSkippedAccountOutput(ZodModel):
  account_number: ZString
  reason: _SkipReason


class SplitPerProjectOutput(ZodModel):
  fiscal_period_id: _Uuid
  journal_entry_id: _Uuid = Field(description="The IB verifikat, corrected in place (same id).")
  applied: ZBool = Field(description="False when the IB already matched the split: nothing was written.")
  accounts_changed: list[ZString]
  accounts_skipped: list[SplitSkippedAccountOutput]
  lines_struck: ZInt
  lines_added: ZInt
  rattelse_log_ids: list[_Uuid]
  fingerprint: ZString


def _opening_balance_lines(lines: Sequence[Fields]) -> list[Fields]:
  """toOpeningBalanceLines: one side per line, rounded to öre."""
  sides: list[Fields] = []
  for line in lines:
    if "amount" in line:
      amount = round_ore(line["amount"])
      debit, credit = (amount, Decimal(0)) if amount > 0 else (Decimal(0), -amount if amount < 0 else Decimal(0))
    else:
      debit, credit = round_ore(line.get("debit_amount", 0)), round_ore(line.get("credit_amount", 0))
    sides.append({"account_number": line["account_number"], "debit_amount": debit, "credit_amount": credit})
  return sides


def _split_outcome(outcome: Mapping[str, Any]) -> OperationOutcome:
  return OperationOutcome(
    ok=outcome["ok"],
    data=outcome.get("data"),
    dry_run=outcome.get("dryRun", False),
    preview=outcome.get("preview"),
    code=outcome.get("code"),
    details=outcome.get("details"),
    message_sv=outcome.get("messageSv"),
    partial_posted_ids=outcome.get("partialPostedIds"),
  )


async def _set_manual(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  balances = {"fiscal_period_id": input_["fiscal_period_id"], "lines": _opening_balance_lines(input_["lines"])}
  return await set_opening_balances(books_context(ctx), balances, dry_run=dry_run, balance_sheet_only=True)


async def _correct(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  balances = {**input_, "lines": _opening_balance_lines(input_["lines"])}
  return await correct_opening_balances(books_context(ctx), balances, dry_run=dry_run, balance_sheet_only=True)


async def _split_preview(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return _split_outcome(await preview_opening_balance_split(ctx.session, ctx.company_id, fiscal_period_id=input_["fiscal_period_id"]))


async def _split(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await split_opening_balances_per_project(
    ctx.session,
    ctx.company_id,
    ctx.user_id,
    fiscal_period_id=input_["fiscal_period_id"],
    expected_fingerprint=input_.get("expected_fingerprint"),
    dry_run=dry_run,
  )
  return _split_outcome(outcome)


def _pin_split(input_: Fields, preview: Fields) -> Fields:
  """The approver saw this split: the commit must apply the same one."""
  fingerprint = preview.get("fingerprint")
  return {**input_, "expected_fingerprint": fingerprint} if isinstance(fingerprint, str) else input_


_META: Fields = {"api_version": "2026-05-12", "request_id": "req_…"}
_LINES_EXAMPLE: list[Fields] = [
  {"account_number": "1930", "amount": 84250.5},
  {"account_number": "1510", "credit_amount": 0, "debit_amount": 12500},
  {"account_number": "2440", "amount": -9800},
  {"account_number": "2081", "amount": -25000},
  {"account_number": "2099", "amount": -61950.5},
]
_LINE_ERRORS = (
  "OB_TOO_FEW_LINES",
  "OB_PNL_ACCOUNT",
  "OB_NON_BALANCE_SHEET_ACCOUNT",
  "OB_UNBALANCED",
  "OB_ACCOUNT_ACTIVATION_FAILED",
)
_SPLIT_PATH = "/api/v1/companies/:companyId/fiscal-periods/:id/opening-balances/split-per-project"

OPENING_BALANCES_SET_MANUAL = Operation(
  id="opening-balances.set-manual",
  kind="write",
  scope="bookkeeping:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Book a fiscal year's ingående balanser (IB) from explicit lines, for a company new to Fortknox.",
    description="Posts the IB verifikat (source_type opening_balance, series A, dated the year's first day) through the bookkeeping engine and links it to the year, as the dashboard's opening balance import does. Lines are balance sheet accounts only (class 1-2), zero rows dropped, at least two left, debit equal to credit. BAS accounts missing from the chart are activated. Refused when the year already has an IB, is closed or locked, or starts on or before the company lock date. Idempotent. Dry-runnable: the dry run previews the verifikat and writes nothing.",
    use_when="The company moved from another system without an SIE file and its first year in Fortknox needs the balances from the previous system's balansräkning.",
    do_not_use_for="Carrying the IB forward from a year closed in Fortknox (POST /fiscal-periods/{id}/opening-balances, or the year-end which does it), an SIE migration (POST /imports/sie brings its own IB), or changing an IB already booked (POST /fiscal-periods/{id}/opening-balances/correct).",
    pitfalls=(
      "A year that already has an IB answers 409 OB_PERIOD_ALREADY_HAS_BALANCES with details.existingEntryId: correct it instead.",
      "Class 3-8 accounts answer 400 OB_PNL_ACCOUNT, class 0 and 9 400 OB_NON_BALANCE_SHEET_ACCOUNT: an IB holds balance sheet accounts only, earlier years' results sit in equity (20xx).",
      "Debit and credit must match to the öre: 400 OB_UNBALANCED with details.diff.",
      "A company lock date on or after the year's start answers 409 OB_SET_COMPANY_LOCK_DATE; a closed or locked year 400 OB_PERIOD_CLOSED or OB_PERIOD_LOCKED.",
      "The IB is a posted verifikat: it is never edited or deleted, only corrected by storno through /opening-balances/correct.",
    ),
    example={
      "request": {"lines": _LINES_EXAMPLE},
      "response": {
        "data": {
          "entry_date": "2026-01-01",
          "fiscal_period_id": "7b3a…",
          "journal_entry_id": "4d2a…",
          "lines_created": 5,
          "total_credit": 96750.5,
          "total_debit": 96750.5,
          "voucher_number": 1,
          "voucher_series": "A",
        },
        "meta": _META,
      },
    },
  ),
  input=SetOpeningBalancesInput,
  output=OpeningBalancesSetOutput,
  error_codes=(
    "OB_PERIOD_NOT_FOUND",
    "OB_PERIOD_CLOSED",
    "OB_PERIOD_LOCKED",
    "OB_PERIOD_ALREADY_HAS_BALANCES",
    "OB_SET_COMPANY_LOCK_DATE",
    *_LINE_ERRORS,
    "OB_EXECUTE_FAILED",
  ),
  http=OperationHttpBinding(
    method="POST", path="/api/v1/companies/:companyId/fiscal-periods/:id/opening-balances/manual", path_params={"id": "fiscal_period_id"}
  ),
  mcp=OperationMcpBinding(
    name="gnubok_set_opening_balances_manual",
    title="Set Opening Balances Manually (Ingående Balans)",
    description="Stage the first ingående balanser of a year from explicit lines (class 1-2, balanced), for a company new to Fortknox without SIE. Refused if the year already has an IB. For a year closed here use gnubok_set_opening_balances.",
    keywords=(
      "ingående balans",
      "ingående balanser",
      "ib",
      "öppningsbalans",
      "startbalans",
      "flytta från annat system",
      "balansräkning förra året",
    ),
    stage=OperationStage(pending_type="set_opening_balances_manual", title=fixed_title("Bokför ingående balanser")),
  ),
  run=_set_manual,
)

OPENING_BALANCES_CORRECT = Operation(
  id="opening-balances.correct",
  kind="write",
  scope="bookkeeping:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Correct a year's ingående balanser by storno: the full corrected IB replaces the old one.",
    description="Books the corrected IB verifikat from the lines given (the complete IB, not a difference), stornoes the old IB verifikat and relinks the year to the new one (BFL 5 kap 5 §: nothing posted is edited). The new verifikat's text references the one it corrects. With cascade=true the per-account change is also carried into every later year's IB; years that are closed, locked, behind the lock date or have a bokslut are skipped and reported. Only for an open, unlocked year with an IB and no bokslut. Idempotent. Dry-runnable: the dry run previews the new verifikat and the per-account change and writes nothing.",
    use_when="The IB booked for a year was wrong (a typo, a balance the previous system corrected later).",
    do_not_use_for="A year without an IB (POST /fiscal-periods/{id}/opening-balances/manual), a single wrong line in an open year (POST /journal-entries/{id}/strike-lines on the IB verifikat corrects inside the same verifikat), or a year that is locked, closed or has a bokslut (unwind those first).",
    pitfalls=(
      "Send the COMPLETE corrected IB: accounts left out end at zero.",
      "A year without an IB answers 409 OB_CORRECT_NO_EXISTING; one with a posted bokslut 409 OB_CORRECT_YEAR_END_EXISTS.",
      "A company lock date on or after the year's start answers 409 OB_COMPANY_LOCK_DATE.",
      "If the storno or relink fails the new IB is stornoed again and 500 OB_CORRECT_FAILED names both entry ids: the year keeps its old IB.",
      "cascade is best effort per later year: read cascade.skipped in the response and correct those years by hand.",
      "Owner or admin only: a member key gets 403 FORBIDDEN before anything is booked.",
    ),
    example={
      "request": {"cascade": True, "lines": _LINES_EXAMPLE},
      "response": {
        "data": {
          "cascade": {"corrected": [], "skipped": []},
          "fiscal_period_id": "7b3a…",
          "journal_entry_id": "8c1e…",
          "lines_created": 5,
          "reversed_entry_id": "4d2a…",
          "total_credit": 96750.5,
          "total_debit": 96750.5,
          "voucher_number": 42,
          "voucher_series": "A",
        },
        "meta": _META,
      },
    },
  ),
  input=CorrectOpeningBalancesInput,
  output=OpeningBalancesCorrectedOutput,
  error_codes=(
    "OB_PERIOD_NOT_FOUND",
    "OB_PERIOD_CLOSED",
    "OB_PERIOD_LOCKED",
    "OB_COMPANY_LOCK_DATE",
    "OB_CORRECT_NO_EXISTING",
    "OB_CORRECT_YEAR_END_EXISTS",
    *_LINE_ERRORS,
    "OB_CORRECT_FAILED",
    "FORBIDDEN",
  ),
  http=OperationHttpBinding(
    method="POST", path="/api/v1/companies/:companyId/fiscal-periods/:id/opening-balances/correct", path_params={"id": "fiscal_period_id"}
  ),
  mcp=OperationMcpBinding(
    name="gnubok_correct_opening_balances",
    title="Correct Opening Balances (Ingående Balans)",
    description="Stage an IB correction by storno: book the complete corrected ingående balanser, reverse the old IB verifikat, relink the year. Optional cascade to later years. Open, unlocked year without bokslut only.",
    keywords=(
      "rätta ingående balans",
      "korrigera ingående balans",
      "fel ingående balans",
      "ändra ib",
      "storno ib",
    ),
    stage=OperationStage(pending_type="correct_opening_balances", title=fixed_title("Rätta ingående balanser")),
  ),
  run=_correct,
)

OPENING_BALANCES_SPLIT_PREVIEW = Operation(
  id="opening-balances.split-per-project-preview",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Preview splitting a year's ingående balanser per project from the previous year's tagged closing balances.",
    description="For the year's IB verifikat, computes the per-project split of each balance sheet account from the previous fiscal year's closing balances per object of the dimensions that carry across years (registry resets_annually = false: projekt, dimension 6). Each such account becomes one line per project plus one untagged remainder (the current IB minus the projects, any sign); the account total never changes. Accounts without a project balance last year, and the VAT accounts (26xx), stay untouched. Answers current and proposed lines per account, which accounts change, unresolved project codes, and blocked (code and Swedish message) when the year is closed, locked, behind the lock date or has a bokslut. Read-only.",
    use_when="A project-filtered ledger opens at zero for a year whose IB was booked before project balances were carried (an IB imported or closed earlier), and the user asks how project balances carry into the new year.",
    do_not_use_for="Changing amounts in the IB (POST /fiscal-periods/{id}/opening-balances/correct) or a year closed after project balances were carried: the year-end already splits the IB per project.",
    pitfalls=(
      "The basis is the previous year in Fortknox as it stands: if that year is still open (source_period_closed false), later bookings there change the split.",
      "A previous year whose own IB was untagged only carries the projects' movements of that year.",
      "An account whose IB already carries a different project split (an IB imported with SIE #OIB, or split by hand) is skipped with skip_reason existing_split, never overwritten.",
      "unresolved_dimensions lists codes missing from the registry: the apply refuses until they exist.",
    ),
    example={
      "response": {
        "data": {
          "accounts": [
            {
              "account_name": "Pågående arbeten",
              "account_number": "1470",
              "current_lines": [
                {"amount": 1800, "credit_amount": 0, "debit_amount": 1800, "dimensions": {}, "journal_entry_line_id": "9c0f…", "line_description": "IB 1470"}
              ],
              "proposed_lines": [
                {"amount": 1300, "credit_amount": 0, "debit_amount": 1300, "dimensions": {"6": "P1"}, "line_description": "Ingående balans: Pågående arbeten"},
                {"amount": 500, "credit_amount": 0, "debit_amount": 500, "dimensions": {}, "line_description": "Ingående balans: Pågående arbeten"},
              ],
              "skip_reason": None,
              "status": "change",
              "total": 1800,
            }
          ],
          "accounts_skipped": 0,
          "accounts_to_change": 1,
          "accounts_unchanged": 0,
          "accumulating_dimensions": ["6"],
          "blocked": None,
          "can_apply": True,
          "changed_amount_sek": 1800,
          "dimension_values": [{"code": "P1", "is_active": True, "name": "Kv. Eken", "sie_dim_no": "6"}],
          "fingerprint": "3f9a…",
          "fiscal_period_id": "7b3a…",
          "fiscal_period_name": "2026",
          "journal_entry_id": "4d2a…",
          "method": "inline_rattelse",
          "source": "previous_year",
          "source_fiscal_period_id": "5e91…",
          "source_fiscal_period_name": "2025",
          "source_period_closed": True,
          "unresolved_dimensions": [],
          "voucher": "A1",
        },
        "meta": _META,
      }
    },
  ),
  input=FiscalYearInput,
  output=SplitPreviewOutput,
  error_codes=(
    "OB_PERIOD_NOT_FOUND",
    "OB_SPLIT_FAILED",
  ),
  http=OperationHttpBinding(method="GET", path=_SPLIT_PATH, path_params={"id": "fiscal_period_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_preview_opening_balance_split",
    title="Preview Opening Balance Split Per Project",
    description="Preview splitting a year's ingående balanser per project (dimension 6) from last year's tagged closing balances: current vs proposed lines per account, totals unchanged, what blocks it. Read-only; apply with gnubok_split_opening_balances_per_project.",
    keywords=(
      "ingående balans per projekt",
      "projektsaldo",
      "ib per projekt",
      "dela upp ib",
      "projekt ingående balans",
      "föra över projektsaldon",
    ),
  ),
  run=_split_preview,
)

OPENING_BALANCES_SPLIT_PER_PROJECT = Operation(
  id="opening-balances.split-per-project",
  kind="write",
  scope="bookkeeping:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Split a year's ingående balanser per project, inside the same IB verifikat (inline rättelse).",
    description="Applies the split GET /fiscal-periods/{id}/opening-balances/split-per-project previews: for each changing account the IB verifikat's lines are struck and replaced by one line per project plus an untagged remainder, inside the same verifikat through the inline rättelse (BFL 5 kap 5 §; the struck lines are kept in the rättelse log with who and when). Account totals never change. Every project code is checked against the dimension registry first; archived projects are kept. Only for an open, unlocked year after the lock date and without a bokslut; there is no storno fallback, because a storno-corrected IB carries no project tags. A split already in place answers applied=false and writes nothing. Idempotent. Dry-runnable: the dry run answers the preview.",
    use_when="The user wants project balances carried into a year whose IB was booked as one line per account, after reviewing the preview.",
    do_not_use_for="Changing IB amounts (POST /fiscal-periods/{id}/opening-balances/correct), or a locked or closed year: open it first.",
    pitfalls=(
      "Pass expected_fingerprint from the preview: if the IB or the previous year changed since, 409 OB_SPLIT_PROPOSAL_CHANGED instead of a different split.",
      "A closed year answers 409 OB_SPLIT_PERIOD_CLOSED, a locked one 409 OB_SPLIT_PERIOD_LOCKED, a lock date covering the IB 409 OB_COMPANY_LOCK_DATE, a posted bokslut 409 OB_CORRECT_YEAR_END_EXISTS.",
      "Project codes missing from the registry answer 409 OB_SPLIT_DIMENSION_UNRESOLVED with details.unresolved.",
      "An account with a foreign-currency IB line or a line-level underlag link, or whose IB already carries a different project split, is skipped (accounts_skipped), never forced.",
      "With nothing to change the apply answers 200 applied=false, but a dry run (and MCP staging) answers 409 OB_SPLIT_NOTHING_TO_DO: there is nothing to approve.",
      "Over 100 new lines run as several inline rättelser. A failure after one committed answers the error with details.accounts_changed and details.rattelse_log_ids; the books stay consistent and a rerun continues from there.",
    ),
    example={
      "request": {"expected_fingerprint": "3f9a…"},
      "response": {
        "data": {
          "accounts_changed": ["1470"],
          "accounts_skipped": [],
          "applied": True,
          "fingerprint": "3f9a…",
          "fiscal_period_id": "7b3a…",
          "journal_entry_id": "4d2a…",
          "lines_added": 2,
          "lines_struck": 1,
          "rattelse_log_ids": ["b7d2…"],
        },
        "meta": _META,
      },
    },
  ),
  input=SplitPerProjectInput,
  output=SplitPerProjectOutput,
  error_codes=(
    "OB_PERIOD_NOT_FOUND",
    "OB_CORRECT_NO_EXISTING",
    "OB_SPLIT_NO_PREVIOUS_YEAR",
    "OB_SPLIT_PERIOD_CLOSED",
    "OB_SPLIT_PERIOD_LOCKED",
    "OB_COMPANY_LOCK_DATE",
    "OB_CORRECT_YEAR_END_EXISTS",
    "OB_SPLIT_DIMENSION_UNRESOLVED",
    "OB_SPLIT_NOTHING_TO_DO",
    "OB_SPLIT_PROPOSAL_CHANGED",
    "OB_SPLIT_REFUSED",
    "OB_SPLIT_FAILED",
  ),
  http=OperationHttpBinding(method="POST", path=_SPLIT_PATH, path_params={"id": "fiscal_period_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_split_opening_balances_per_project",
    title="Split Opening Balances Per Project",
    description="Stage splitting a year's IB verifikat per project from last year's tagged closing balances, as an inline rättelse of the same verifikat. Totals unchanged; open, unlocked year without bokslut only. Preview first with gnubok_preview_opening_balance_split.",
    keywords=(
      "dela upp ingående balans per projekt",
      "ib per projekt",
      "projektsaldon nytt år",
      "föra över projektsaldon",
    ),
    stage=OperationStage(pending_type="split_opening_balances_per_project", title=fixed_title("Dela upp ingående balanser per projekt"), pin_params=_pin_split),
  ),
  run=_split,
)

OPENING_BALANCE_OPERATIONS = (
  OPENING_BALANCES_SET_MANUAL,
  OPENING_BALANCES_CORRECT,
  OPENING_BALANCES_SPLIT_PREVIEW,
  OPENING_BALANCES_SPLIT_PER_PROJECT,
)
