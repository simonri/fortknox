"""POST /reports/vat-declaration/rc-basis-gaps/fix (port of src/app/api/reports/vat-declaration/rc-basis-gaps/fix/route.ts),
registered on the reports router: adds the basis a posted verifikat with fiktiv moms (2614/2624/2634) lacks, one basbelopp pair
(44xx/45xx debit, 4598 credit) per momssats that falls short, by storno and a corrected verifikat (BFL 5 kap. 5 §).

What is missing is read again here with the gap scan's own rule and only that is added: the worklist row is a snapshot, and a basis
the verifikat already reports, on a BAS basis account or on a cost line whose momskod reports ruta 20-24, would otherwise count the
purchase twice (crm#1096). Refused with nothing written when nothing is missing, when the basis is reported at another momssats than
the fiktiv moms, when a line's account is in ruta 20-24 at no momssats, or when the kontoplan reads the pair's account at another."""

from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.bookkeeping import engine, posting_port
from api.bookkeeping.ledger_business_events import correction_business_events
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.posted_line_input import posted_line_as_input
from api.bookkeeping.service import BookkeepingDatabaseError, CannotCorrectNonPostedError, EntryAlreadyReversedError, is_bookkeeping_error
from api.common.api_schemas._shared import Uuid
from api.common.dates import today_iso_stockholm
from api.common.error_messages import UNDEFINED, get_error_message
from api.common.errors import error_response, extract_bookkeeping_details, is_period_lock_refusal
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZodModel, max_len
from api.money import round_ore, to_double
from api.reports.endpoints import data_response, refused, router
from api.reports.rc_basis_gaps import (
  RATE_BY_OUTPUT,
  RC_BASIS_SKIPPED_SOURCE_TYPE,
  RC_BASIS_TOLERANCE,
  RcBasisAtRate,
  is_rc_basis_gap,
  missing_rc_basis,
  rc_basis_reading,
  read_verifikat_rc_basis,
)
from api.reports.vat_revenue_accounts import fetch_dynamic_vat_accounts
from api.vat.moms_box_mapping import VatBasisKind, vat_basis_account

__all__ = ["router"]

type SupplierType = Literal["eu_business", "non_eu_business", "swedish_business"]
type SupplyType = Literal["service", "goods"]


class RateClassificationSchema(ZodModel):
  rcOutputAccount: Literal["2614", "2624", "2634"]
  supplierType: SupplierType
  supplyType: SupplyType


class FixGapSchema(ZodModel):
  entryId: Uuid
  supplierType: SupplierType
  supplyType: SupplyType
  # The classification of one momssats where it differs from the one above: EU goods at 12 % and an EU service at 25 % on one
  # verifikat go in ruta 20 and ruta 21.
  perOutputAccount: Annotated[list[RateClassificationSchema], max_len(3)] = OMIT


# Goods from outside the EU are import VAT (ruta 50 and 60-62), not reverse charge.
_BASIS_KIND: dict[tuple[str, str], VatBasisKind] = {
  ("eu_business", "service"): "eu_services",
  ("eu_business", "goods"): "eu_goods",
  ("non_eu_business", "service"): "non_eu_services",
  ("swedish_business", "service"): "domestic_services",
  ("swedish_business", "goods"): "domestic_goods",
}


class _RefusedError(Exception):
  def __init__(self, code: str, details: Mapping[str, Any], message_sv: str | None = None, message_en: str | None = None) -> None:
    super().__init__(code)
    self.code, self.details, self.message_sv, self.message_en = code, details, message_sv, message_en

  def response(self, ctx: RouteContext) -> JSONResponse:
    return refused(ctx, self.code, details=self.details, message_sv=self.message_sv, message_en=self.message_en)


def _already_reversed(entry_id: str) -> _RefusedError:
  """A stale row whose verifikat was corrected in another tab or by an earlier click: the storno left it reversed."""
  return _RefusedError(
    "VAT_RC_BASIS_NOTHING_MISSING",
    {"entryId": entry_id, "reason": "reversed"},
    "Verifikationen har redan rättats med storno, så det finns inget kvar att korrigera på den. Ladda om sidan så uppdateras listan.",
    "The voucher has already been reversed, so there is nothing to correct on it. Reload the page to refresh the list.",
  )


def _percent(rate: float) -> int:
  return round(rate * 100)


def _rates_label(rates: Sequence[RcBasisAtRate]) -> str:
  return " och ".join(f"{_percent(rate['rate'])} %" for rate in rates)


def _refuse_unrated(entry_id: str, accounts: Sequence[str]) -> None:
  """The declaration counts these accounts in ruta 20-24 at no momssats, so no basis can be judged missing or complete until the
  kontoplan says which they report at."""
  if not accounts:
    return
  one, named = len(accounts) == 1, ", ".join(accounts)
  konto, kontot = ("Konto", "kontot") if one else ("Kontona", "kontona")
  raise _RefusedError(
    "VAT_RC_BASIS_ACCOUNT_WITHOUT_RATE",
    {"entryId": entry_id, "accounts": accounts},
    f"{konto} {named} har en momskod för omvänd skattskyldighet men ingen Standard moms på 25, 12 eller 6 % i kontoplanen. "
    + f"Deklarationen tar ändå med {kontot} i ruta 20-24 men kan inte knyta basbeloppet till den fiktiva momsen, "
    + "så ett basbelopp till skulle räkna inköpet två gånger. Välj samma sats som den fiktiva momsen under "
    + f"Standard moms på {kontot} i kontoplanen, eller ta bort momskoden om {kontot} inte ska redovisas i ruta 20-24, och ladda sedan om sidan.",
    f"{'Account' if one else 'Accounts'} {named} {'has' if one else 'have'} a reverse-charge VAT code but no "
    + '"Standard moms" (default VAT rate) of 25, 12 or 6 % in the chart of accounts. The declaration still counts '
    + f"{'it' if one else 'them'} in boxes 20-24 but cannot pair the basis with the reverse-charge VAT, so another "
    + 'basis would count the purchase twice. Set "Standard moms" to the rate of the reverse-charge VAT in the '
    + f"chart of accounts, or remove the VAT code if {'it' if one else 'they'} should not report in boxes 20-24, and reload the page.",
  )


def _gaps_of(entry_id: str, rates: Sequence[RcBasisAtRate]) -> list[RcBasisAtRate]:
  gaps = [rate for rate in rates if is_rc_basis_gap(rate)]
  if not gaps:
    messages: tuple[str, ...] = ()
    if not any(rate["rcOutputAmount"] > RC_BASIS_TOLERANCE for rate in rates):
      messages = (
        "Verifikationen har ingen fiktiv moms på 2614, 2624 eller 2634 som kräver basbelopp, så det finns inget att korrigera.",
        "The voucher has no reverse-charge VAT on 2614, 2624 or 2634 that needs a basis, so there is nothing to correct.",
      )
    raise _RefusedError("VAT_RC_BASIS_NOTHING_MISSING", {"entryId": entry_id, "rates": rates}, *messages)
  # Basis beyond what the fiktiv moms at its momssats implies is a wrong momssats, not a missing basis.
  misplaced = [
    rate for rate in rates if not is_rc_basis_gap(rate) and round_ore(rate["reportedBasisAmount"] - max(rate["expectedBasisAmount"], 0)) > RC_BASIS_TOLERANCE
  ]
  if misplaced:
    raise _RefusedError(
      "VAT_RC_BASIS_RATE_MISMATCH",
      {"entryId": entry_id, "rates": rates},
      f"Verifikationen redovisar redan basbelopp i ruta 20-24, men med en annan momssats ({_rates_label(misplaced)}) "
      + f"än den fiktiva momsen ({_rates_label(gaps)}). Ett basbelopp till skulle räkna inköpet två gånger. "
      + "Rätta momssatsen med rättelse eller storno av verifikationen, eller kontrollera kontots Standard moms i kontoplanen.",
      f"The voucher already reports a basis in boxes 20-24, but at another VAT rate ({_rates_label(misplaced)}) "
      + f"than its reverse-charge VAT ({_rates_label(gaps)}). Another basis would count the purchase twice. "
      + 'Correct the rate by correcting or reversing the voucher, or check the account\'s "Standard moms" in the chart of accounts.',
    )
  return gaps


def _basis_account(entry_id: str, gap: RcBasisAtRate, supplier: str, supply: str, accounts: Mapping[str, Any]) -> str:
  output = gap["rcOutputAccount"]
  kind = _BASIS_KIND.get((supplier, supply))
  account = vat_basis_account(kind, RATE_BY_OUTPUT[output]) if kind else None
  if account is None:
    raise _RefusedError(
      "VALIDATION_ERROR",
      {"entryId": entry_id, "rcOutputAccount": output, "supplierType": supplier, "supplyType": supply},
      "Varor från leverantörer utanför EU hanteras som import (ruta 50/60-62), inte omvänd skattskyldighet. "
      + "Korrigera verifikationen manuellt med importmoms på 2615/4545.",
      "Goods from suppliers outside the EU are imports (boxes 50/60-62), not reverse charge. " + "Correct the voucher by hand with import VAT on 2615/4545.",
    )
  # The declaration must read the pair at the momssats of the fiktiv moms it answers, or it closes nothing.
  if rc_basis_reading(account, accounts) != gap["rate"]:
    percent = _percent(gap["rate"])
    raise _RefusedError(
      "VAT_RC_BASIS_ACCOUNT_RATE_CONFLICT",
      {"entryId": entry_id, "account": account, "rate": gap["rate"], "rcOutputAccount": output},
      f"Konto {account}, där basbeloppet för {percent} % ska bokföras, redovisas inte i ruta 20-24 med "
      + f"{percent} % enligt kontoplanen, så det skulle inte täcka den fiktiva momsen på {output}. "
      + f"Kontrollera momskoden och välj {percent} % under Standard moms på konto {account} i kontoplanen, och ladda sedan om sidan.",
      f"Account {account}, where the {percent} % basis goes, does not report in boxes 20-24 at {percent} % "
      + f"according to the chart of accounts, so it would not cover the reverse-charge VAT on {output}. "
      + f'Check its VAT code and set "Standard moms" to {percent} % on account {account} in the chart of accounts, and reload the page.',
    )
  return account


def _basis_lines(basis: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  return [
    line
    for pair in basis
    for line in (
      {
        "account_number": pair["account"],
        "debit_amount": pair["amount"],
        "credit_amount": 0,
        "line_description": f"Basbelopp omvänd skattskyldighet {_percent(pair['rate'])}%",
      },
      {
        "account_number": "4598",
        "debit_amount": 0,
        "credit_amount": pair["amount"],
        "line_description": f"Motkonto beräknad omvänd moms {_percent(pair['rate'])}%",
      },
    )
  ]


async def _missing_basis(ctx: RouteContext, body: FixGapSchema, entry: Mapping[str, Any]) -> list[dict[str, Any]]:
  """One {rate, account, amount} per momssats of the verifikat that falls short."""
  if entry["status"] == "reversed":
    raise _already_reversed(body.entryId)
  if entry["status"] != "posted":
    raise _RefusedError("JOURNAL_ENTRY_NOT_FOUND", {"entryId": body.entryId, "reason": f"entry is {entry['status']}, expected posted"})
  if entry["source_type"] == RC_BASIS_SKIPPED_SOURCE_TYPE:
    raise _RefusedError(
      "VAT_RC_BASIS_NOTHING_MISSING",
      {"entryId": body.entryId, "reason": "vat_settlement"},
      "Verifikationen är en momsredovisning. Den nollställer momskontona och ska inte ha något basbelopp, "
      + "så det finns inget att korrigera. Ladda om sidan så uppdateras listan.",
      "The voucher is a VAT settlement. It clears the VAT accounts and has no basis of its own, "
      + "so there is nothing to correct. Reload the page to refresh the list.",
    )
  try:
    accounts = await fetch_dynamic_vat_accounts(ctx.session, ctx.company_id)
  except Exception as error:
    ctx.log.error("rc-basis-gap fix: momskod lookup failed", error=str(error), entryId=body.entryId)  # noqa: TRY400 - as the TS logged it
    raise _RefusedError("VAT_REPORT_GENERATION_FAILED", {"reason": "Kontoplanens momskoder kunde inte läsas."}) from error
  read = read_verifikat_rc_basis(entry["lines"], accounts)
  _refuse_unrated(body.entryId, read["unratedAccounts"])
  own = {choice.rcOutputAccount: choice for choice in reversed(body.perOutputAccount or [])}
  basis: list[dict[str, Any]] = []
  for gap in _gaps_of(body.entryId, read["rates"]):
    choice = own.get(gap["rcOutputAccount"], body)
    account = _basis_account(body.entryId, gap, choice.supplierType, choice.supplyType, accounts)
    basis.append({"rate": gap["rate"], "account": account, "amount": to_double(missing_rc_basis(gap))})
  return basis


@router.post("/reports/vat-declaration/rc-basis-gaps/fix", summary="Add the missing reverse-charge basis of a verifikat", response_model=None)
@with_route_context("report.vat_declaration.rc_basis_gaps.fix", require_write=True)
async def fix_rc_basis_gap(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, FixGapSchema)
  except ValidationFailed as failed:
    return failed.response
  entry = await engine.entry_with_lines(ctx.session, body.entryId)
  if entry is None or str(entry["company_id"]) != str(ctx.company_id):
    return refused(ctx, "JOURNAL_ENTRY_NOT_FOUND", details={"entryId": body.entryId})
  try:
    basis = await _missing_basis(ctx, body, entry)
  except _RefusedError as refusal:
    return refusal.response(ctx)
  # The original lines are copied whole, dimensions included, so the corrected verifikat keeps every tag the storno reverses.
  lines = [*(posted_line_as_input(line) for line in entry["lines"]), *_basis_lines(basis)]
  try:
    correction = await posting_port.correct_journal_entry(
      ctx.session,
      ctx.company_id,
      ctx.user.id,
      entry_id=body.entryId,
      **correction_business_events(
        entry_id=body.entryId,
        occurred_on=today_iso_stockholm,
        link_basis=lambda: link_basis_columns("user_created"),
        mapping_version=lambda: mapping_version("vatRcBasisFix"),
      ),
      correction={"lines": lines},
    )
  except Exception as error:
    return _correction_refused(ctx, body.entryId, error)
  return data_response({"reversalId": correction["reversal"]["id"], "correctedId": correction["corrected"]["id"], "basis": basis})


def _correction_refused(ctx: RouteContext, entry_id: str, error: Exception) -> JSONResponse:
  # The loser of a concurrent click: posted when this request read it, reversed when the storno ran.
  if isinstance(error, EntryAlreadyReversedError) or (isinstance(error, CannotCorrectNonPostedError) and error.currentStatus == "reversed"):  # type: ignore[attr-defined]
    return _already_reversed(entry_id).response(ctx)
  # A lock refuses the storno in the database. The English stays the registry's: the error's own is the database failure's.
  if is_period_lock_refusal(error):
    return refused(ctx, "PERIOD_LOCKED", message_sv=get_error_message(error), details={"entryId": entry_id})
  # Any other refusal keeps its registry code and details, and says what to fix in the message, all the worklist row shows.
  if is_bookkeeping_error(error) and not isinstance(error, BookkeepingDatabaseError):
    code, details = extract_bookkeeping_details(error)
    return refused(
      ctx,
      code,
      reason=str(error),
      message_sv=get_error_message(error),
      message_en=get_error_message(error, locale="en"),
      details={"entryId": entry_id} if details is UNDEFINED or details is None else details,
    )
  return error_response(error, ctx.log, request_id=ctx.request_id, details={"entryId": entry_id})
