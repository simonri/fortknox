"""The förenklat årsbokslut of a räkenskapsår, one implementation behind every door
(src/lib/bokslut/forenklat-arsbokslut/service.ts): the dashboard routes under
/bookkeeping/fiscal-periods/{id}/forenklat-arsbokslut, the v1 report operation with its MCP read, and the v1 PDF route.
Read-only: it reads the closed books and the stored inputs.

Which form gets it is a profile capability (prepares_forenklat_arsbokslut): an ideell förening under BFNAR 2010:1 today. The
figures come from engine.py; this module loads the books, adds the checks that need more than the trial balance (the
eligibility confirmation, invoiced medlemsavgifter) and renders the PDF."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report.trial_balance import TrialBalancePair
from api.bookkeeping import period_service
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.closing import repository, settings_repository
from api.closing.forenklat_arsbokslut.engine import K1EngineInput, compute_forenklat_arsbokslut
from api.closing.forenklat_arsbokslut.inputs_service import ForenklatArsbokslutSignatory, get_forenklat_arsbokslut_inputs, save_forenklat_arsbokslut_inputs
from api.closing.forenklat_arsbokslut.types import K1Check, K1StatementRow, K1Totals
from api.common.zod import js_trim
from api.companies.entity_type import legal_form_glossary, prepares_forenklat_arsbokslut, resolve_company_entity_type, result_closing_accounts
from api.reports import ledgers
from api.reports import service as reports

# BAS sub-account the förening's chart seeds for medlemsavgifter.
MEMBER_FEE_ACCOUNT = "3901"


class ForenklatArsbokslutPeriod(TypedDict):
  fiscal_period_id: str
  name: str
  period_start: str
  period_end: str


class ForenklatArsbokslutFiscalPeriod(ForenklatArsbokslutPeriod):
  is_closed: bool


class ForenklatArsbokslutCompany(TypedDict):
  name: str
  org_number: str | None


class ForenklatArsbokslutEligibility(TypedDict):
  confirmed: bool
  confirmed_at: str | None


class ForenklatArsbokslut(TypedDict):
  # BFNAR 2010:1: the only allmänt råd modelled.
  regelverk: str
  company: ForenklatArsbokslutCompany
  fiscal_period: ForenklatArsbokslutFiscalPeriod
  # The comparison year, or None in the first year (or when it could not be read: see warnings).
  previous_period: ForenklatArsbokslutPeriod | None
  resultatrakning: list[K1StatementRow]
  balansrakning: list[K1StatementRow]
  totals: K1Totals
  eligibility: ForenklatArsbokslutEligibility
  notes: str | None
  signatories: list[ForenklatArsbokslutSignatory]
  # Why the PDF is refused; empty when it can be made.
  blockers: list[K1Check]
  warnings: list[K1Check]


@dataclass(frozen=True, slots=True)
class ForenklatArsbokslutFile:
  bytes: bytes
  filename: str
  content_type: str


class ForenklatArsbokslutWrongFormError(Exception):
  def __init__(self) -> None:
    super().__init__("The company's legal form does not prepare a förenklat årsbokslut")


class ForenklatArsbokslutPeriodNotFoundError(Exception):
  def __init__(self) -> None:
    super().__init__("Fiscal period not found")


ELIGIBILITY_BLOCKER: K1Check = {
  "code": "ELIGIBILITY_NOT_CONFIRMED",
  "message": "Bekräfta att föreningen får upprätta förenklat årsbokslut: nettoomsättningen med medlemsavgifter, gåvor och bidrag är "
  + "normalt högst tre miljoner kronor, föreningen är inte moderföretag i en koncern och årsbokslutet omfattar alla föreningens "
  + "verksamheter (BFL 6 kap. 3 §, BFNAR 2010:1 punkterna 1.1 och 1.2).",
}

LEDGER_UNREAD_WARNING: K1Check = {
  "code": "MEMBER_FEE_RECEIVABLES",
  "message": "Kundreskontran kunde inte läsas, så det gick inte att kontrollera att inga obetalda medlemsavgifter ligger bland "
  + "kundfordringarna (BFNAR 2010:1 punkt 6.48). Kontrollera dem manuellt.",
}


async def _year_balances(session: AsyncSession, company_id: UUID, period_id: str) -> TrialBalancePair:
  """The balansräkning reads the books with the resultatavslut, the resultaträkning without it ('exclude-final'): booked
  avskrivningar, bokslutsdispositioner and skatt stay on the form."""
  full = await reports.generate_trial_balance(session, company_id, period_id, closing_entry="include")
  pre_closing = await reports.generate_trial_balance(session, company_id, period_id, closing_entry="exclude-final")
  return TrialBalancePair(full["rows"], pre_closing["rows"])


async def _open_member_fee_invoices(session: AsyncSession, company_id: UUID, balansdag: str) -> list[str]:
  """Customer invoices unpaid on the balansdag that carry a medlemsavgift line: a medlemsavgift is income when paid and never a
  kundfordran (BFNAR 2010:1 6.48, 7.1). Read from the kundreskontra as of the balansdag."""
  ledger = await ledgers.generate_ar_ledger(session, company_id, balansdag)
  unpaid = [invoice for entry in ledger["entries"] for invoice in entry["invoices"]]
  if not unpaid:
    return []
  ids = [UUID(str(invoice["invoice_id"])) for invoice in unpaid]
  with_fees = await repository.invoices_with_revenue_account(session, company_id, ids, MEMBER_FEE_ACCOUNT)
  return [invoice["invoice_number"] for invoice in unpaid if str(invoice["invoice_id"]) in with_fees]


def _member_fee_receivables_warning(invoice_numbers: Sequence[str]) -> K1Check:
  one = len(invoice_numbers) == 1
  shown = ", ".join(str(number) for number in invoice_numbers[:5])
  more = f" och {len(invoice_numbers) - 5} till" if len(invoice_numbers) > 5 else ""
  return {
    "code": "MEMBER_FEE_RECEIVABLES",
    "message": f"{'Faktura' if one else 'Fakturorna'} {shown}{more} med medlemsavgift (konto {MEMBER_FEE_ACCOUNT}) var "
    + f"{'obetald' if one else 'obetalda'} på balansdagen. En medlemsavgift tas inte upp som kundfordran och är intäkt först när den "
    + "betalas (BFNAR 2010:1 punkterna 6.48 och 7.1). Kontrollera kundfordringarna och medlemsavgifterna.",
  }


async def _member_fee_warnings(session: AsyncSession, company_id: UUID, balansdag: str) -> list[K1Check]:
  try:
    async with session.begin_nested():
      invoices = await _open_member_fee_invoices(session, company_id, balansdag)
  except Exception:
    return [LEDGER_UNREAD_WARNING]
  return [_member_fee_receivables_warning(invoices)] if invoices else []


def _capitalize(word: str) -> str:
  return word[:1].upper() + word[1:]


def _period(row: Mapping[str, Any]) -> ForenklatArsbokslutPeriod:
  return {"fiscal_period_id": row["id"], "name": row["name"], "period_start": row["period_start"], "period_end": row["period_end"]}


async def build_forenklat_arsbokslut(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> ForenklatArsbokslut:
  """The förenklat årsbokslut for a räkenskapsår. Raises on a period that is not the company's and on the wrong form."""
  period_id = UUID(str(fiscal_period_id))
  period = await repository.statement_period(session, company_id, period_id)
  if period is None:
    raise ForenklatArsbokslutPeriodNotFoundError
  company = await settings_repository.statement_company(session, company_id)
  inputs = await get_forenklat_arsbokslut_inputs(session, company_id, period_id)

  form = await resolve_company_entity_type(session, company_id, company.entity_type if company else None)
  regelverk = prepares_forenklat_arsbokslut(form)
  closing_account = result_closing_accounts(form)["closing"]
  if not regelverk or not closing_account:
    raise ForenklatArsbokslutWrongFormError

  current = await _year_balances(session, company_id, period.id)
  previous_row = await period_service.resolve_previous_fiscal_period(session, company_id, asdict(period))

  # A comparison year that cannot be read downgrades to a warning: the document is still the year's figures, and the warning says
  # what is missing.
  previous: TrialBalancePair | None = None
  if previous_row:
    try:
      async with session.begin_nested():
        previous = await _year_balances(session, company_id, previous_row["id"])
    except Exception:
      previous = None

  computed = compute_forenklat_arsbokslut(
    K1EngineInput(
      current=current,
      previous=previous,
      previous_unavailable=previous_row is not None and previous is None,
      is_closed=period.is_closed,
      closing_account=closing_account,
    )
  )
  confirmed = inputs["eligibility_confirmed_at"] is not None
  return {
    "regelverk": regelverk,
    "company": {
      "name": js_trim((company.company_name if company else None) or "") or _capitalize(legal_form_glossary(form).entity),
      "org_number": company.org_number if company else None,
    },
    "fiscal_period": {**_period(asdict(period)), "is_closed": period.is_closed},
    "previous_period": _period(previous_row) if previous_row and previous else None,
    "resultatrakning": computed["resultatrakning"],
    "balansrakning": computed["balansrakning"],
    "totals": computed["totals"],
    "eligibility": {"confirmed": confirmed, "confirmed_at": inputs["eligibility_confirmed_at"]},
    "notes": inputs["notes"],
    "signatories": inputs["signatories"],
    "blockers": computed["blockers"] if confirmed else [*computed["blockers"], ELIGIBILITY_BLOCKER],
    "warnings": [*computed["warnings"], *await _member_fee_warnings(session, company_id, period.period_end)],
  }


# ── Doors: an OperationOutcome for v1, MCP and the dashboard routes ──


def _failure(ctx: OperationContext, error: Exception) -> OperationOutcome:
  if isinstance(error, ForenklatArsbokslutWrongFormError):
    return OperationOutcome(ok=False, code="FORENKLAT_ARSBOKSLUT_WRONG_LEGAL_FORM")
  if isinstance(error, ForenklatArsbokslutPeriodNotFoundError):
    return OperationOutcome(ok=False, code="FISCAL_PERIOD_NOT_FOUND")
  ctx.log.error("förenklat årsbokslut generation failed", exc_info=error)
  return OperationOutcome(ok=False, code="REPORT_GENERATION_FAILED")


async def get_forenklat_arsbokslut(ctx: OperationContext, fiscal_period_id: str) -> OperationOutcome:
  try:
    async with ctx.session.begin_nested():
      return OperationOutcome(ok=True, data=await build_forenklat_arsbokslut(ctx.session, ctx.company_id, fiscal_period_id))
  except Exception as error:
    return _failure(ctx, error)


async def update_forenklat_arsbokslut_inputs(ctx: OperationContext, fiscal_period_id: str, update: Mapping[str, Any]) -> OperationOutcome:
  """Save the year's eligibility confirmation, notes or signatories. The period must be the company's and the form one that
  prepares a förenklat årsbokslut. Not gated on the period lock: these are the document's own inputs, written after the year is
  closed, never bokföring."""
  try:
    async with ctx.session.begin_nested():
      period_id = UUID(str(fiscal_period_id))
      if await repository.fiscal_period_or_raise(ctx.session, ctx.company_id, period_id) is None:
        return OperationOutcome(ok=False, code="FISCAL_PERIOD_NOT_FOUND")
      form = await resolve_company_entity_type(ctx.session, ctx.company_id, await settings_repository.settings_entity_type(ctx.session, ctx.company_id))
      if not prepares_forenklat_arsbokslut(form):
        return OperationOutcome(ok=False, code="FORENKLAT_ARSBOKSLUT_WRONG_LEGAL_FORM")
      return OperationOutcome(ok=True, data=await save_forenklat_arsbokslut_inputs(ctx.session, ctx.company_id, ctx.user_id, period_id, update))
  except Exception as error:
    return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error)


async def get_forenklat_arsbokslut_pdf_file(ctx: OperationContext, fiscal_period_id: str) -> OperationOutcome:
  """The PDF as a ForenklatArsbokslutFile, refused with the reasons while any blocker holds: the title "Förenklat årsbokslut" may
  only be used on a document that meets the law."""
  # Jinja2 and the template load with the PDF, not with every module that reaches this one.
  from api.closing.forenklat_arsbokslut.pdf import render_forenklat_arsbokslut_pdf

  built = await get_forenklat_arsbokslut(ctx, fiscal_period_id)
  if not built.ok:
    return built
  report: ForenklatArsbokslut = built.data
  if report["blockers"]:
    reason = " ".join(blocker["message"] for blocker in report["blockers"])
    return OperationOutcome(ok=False, code="FORENKLAT_ARSBOKSLUT_BLOCKED", details={"reason": reason, "blockers": report["blockers"]})
  try:
    content = await render_forenklat_arsbokslut_pdf(report)
  except Exception as error:
    return _failure(ctx, error)
  period_end = re.sub(r"[^\w.-]", "_", report["fiscal_period"]["period_end"], flags=re.ASCII)
  return OperationOutcome(ok=True, data=ForenklatArsbokslutFile(content, f"forenklat-arsbokslut-{period_end}.pdf", "application/pdf"))
