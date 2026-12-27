"""The report behind the bokslut wizard's preflight step (src/lib/bokslut/readiness-aggregator.ts): validate_year_end_readiness, which
owns the legally required checks, with the year's own findings on top. A finding is a reminder, never a blocker, and a read that fails
costs only its reminder. The report is a JSON response body with Accounted's keys."""

from collections.abc import Awaitable, Mapping, Sequence
from typing import Any, Literal, NamedTuple, NotRequired, TypedDict
from uuid import UUID

import structlog
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_gaps import describe_fiscal_year_gap, find_fiscal_year_gaps
from api.bookkeeping.rows import pg_error_message
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.closing import repository, settings_repository
from api.closing.asset_register_tie_out import asset_register_differences
from api.closing.enskild_firma.declaration_preview import compute_ef_declaration_preview
from api.common.format import format_currency
from api.common.port_stub import PortStub
from api.common.refusal import coded_refusal
from api.common.shared_types import EntityType
from api.companies.entity_type import files_income_return, resolve_company_entity_type
from api.reconciliation.accounts import list_reconciliation_accounts
from api.reconciliation.bank_reconciliation import get_reconciliation_status
from api.reconciliation.cash_account_scope import resolve_cash_account_scope
from api.reports import service as reports
from api.transactions.bank_rows_booked_twice import bank_rows_booked_twice

log = structlog.get_logger("bokslut-readiness")

# The booked surplus above which positive räntefördelning is worth a reminder (the spärrbelopp).
_RANTEFORDELNING_SPARRBELOPP = 50_000


class BokslutReminder(TypedDict):
  # Stable id: the wizard suppresses duplicates and links to docs by it.
  code: str
  severity: Literal["info", "warning"]
  message: str
  # Where the finding is resolved.
  href: NotRequired[str]


class ReadinessReconciliation(TypedDict):
  is_reconciled: bool
  unmatched_transaction_count: int
  unmatched_gl_line_count: int
  difference: float


class ReadinessPeriod(TypedDict):
  id: str
  name: str
  period_start: str
  period_end: str
  is_closed: bool
  locked_at: str | None
  closing_entry_id: str | None


class BokslutReadinessReport(TypedDict):
  # True when nothing blocks the year-end.
  ready: bool
  blockers: list[str]
  # The same blockers, in the same order, with the stable codes the wizard attaches remediation links by.
  blockerItems: list[dict[str, str]]
  warnings: list[str]
  reminders: list[BokslutReminder]
  draftCount: int
  unexplainedGapCount: int
  trialBalanceBalanced: bool
  reconciliation: ReadinessReconciliation | None
  period: ReadinessPeriod
  entityType: EntityType
  # The wizard asks "bokslutet redan gjort i ett tidigare program?" only when the year holds imported history.
  holdsImportedHistory: bool
  rawValidation: dict[str, Any]


class _TieOut(NamedTuple):
  code: str
  ledger: str
  account: str
  unpaid: str
  href: str


_RECEIVABLES = _TieOut("ar_reconciliation_mismatch", "Kundreskontran", "1510", "kundfakturor", "/reports/kundreskontra")
_PAYABLES = _TieOut("ap_reconciliation_mismatch", "Leverantörsreskontran", "2440", "leverantörsfakturor", "/reports/supplier-ledger")


def _kronor(amount: Any) -> str:
  """An öre-rounded amount as `toFixed(2)` prints it."""
  return f"{amount:.2f}"


async def _advisory[Read](session: AsyncSession, what: str, company_id: UUID, fiscal_period_id: str, read: Awaitable[Read]) -> Read | None:
  try:
    async with session.begin_nested():
      return await read
  except PortStub:
    raise
  except Exception as error:
    log.warning(f"{what} failed; left out of the readiness report", companyId=str(company_id), fiscalPeriodId=fiscal_period_id, error=str(error))
    return None


async def _bank_snapshot(session: AsyncSession, company_id: UUID, period: ReadinessPeriod) -> ReadinessReconciliation:
  # Scoped to one cash account: without it the bank side pools every SEK account while the ledger side stays on 1930, a difference with
  # nothing to match. A failed lookup raises, so it never falls back to the pool.
  scope = await resolve_cash_account_scope(session, company_id)
  status = await get_reconciliation_status(
    session, company_id, period["period_start"], period["period_end"], scope.account_number, scope.currency, scope.cash_account_id, scope.include_unassigned
  )
  return {
    "is_reconciled": status["is_reconciled"],
    "unmatched_transaction_count": status["unmatched_transaction_count"],
    "unmatched_gl_line_count": status["unmatched_gl_line_count"],
    "difference": float(status["difference"]),
  }


def _bank_reminder(reconciliation: ReadinessReconciliation) -> BokslutReminder | None:
  if reconciliation["is_reconciled"]:
    return None
  unmatched = reconciliation["unmatched_transaction_count"]
  message = (
    f"{unmatched} banktransaktioner är inte matchade. Avstäm banken innan bokslut."
    if unmatched > 0
    else f"Bankavstämningen visar en differens på {_kronor(reconciliation['difference'])} kr."
  )
  return {"code": "bank_reconciliation_incomplete", "severity": "warning", "message": message, "href": "/reconciliation"}


def _booked_twice_reminder(rows: Sequence[Mapping[str, Any]]) -> BokslutReminder | None:
  """The extra copies by voucher number, so the owner can reverse them."""
  extras = sorted(
    (extra for row in rows for extra in row["extra_entries"] or ()),
    key=lambda extra: ("A" if extra["voucher_series"] is None else extra["voucher_series"], extra["voucher_number"] or 0),
  )
  if not extras:
    return None
  named = ", ".join(format_voucher(extra) for extra in extras[:3])
  more = f" (och {len(extras) - 3} till)" if len(extras) > 3 else ""
  head = "1 banktransaktion är bokförd" if len(rows) == 1 else f"{len(rows)} banktransaktioner är bokförda"
  copies = (
    f"verifikat {named} är en extra kopia. Återför den med en storno"
    if len(extras) == 1
    else f"verifikat {named}{more} är extra kopior. Återför varje extra kopia med en storno"
  )
  return {
    "code": "bank_row_booked_twice",
    "severity": "warning",
    "message": f"{head} mer än en gång med samma rader: {copies}, så att bankkontot stämmer med banken.",
    "href": f"/bookkeeping/{extras[0]['journal_entry_id']}",
  }


def _tie_out_reminder(tie_out: _TieOut, result: Mapping[str, Any]) -> BokslutReminder | None:
  """A warning and never a blocker: a difference can be legitimate, a partial payment settled at another rate than the invoice's."""
  if result["is_reconciled"]:
    return None
  unconverted = result["unconverted_fx_count"]
  message = (
    f"{tie_out.ledger} kan inte stämmas av mot konto {tie_out.account}: {unconverted} fakturor i utländsk valuta saknar valutakurs."
    if unconverted > 0
    else f"{tie_out.ledger} stämmer inte mot konto {tie_out.account}: differens {_kronor(result['difference'])} kr. "
    + f"Kontrollera obetalda {tie_out.unpaid} innan bokslut."
  )
  return {"code": tie_out.code, "severity": "warning", "message": message, "href": tie_out.href}


async def _sign_off_reminder(session: AsyncSession, company_id: UUID, period: ReadinessPeriod) -> BokslutReminder | None:
  """Bokslutsbilagor: every balance account signed off per balansdagen is what Reko 760/765 asks for."""
  closing_day = period["period_end"]
  accounts = await list_reconciliation_accounts(
    session, company_id, today=closing_day, window_from=period["period_start"], window_to=closing_day, with_status=False
  )
  live = [account for account in accounts if not account["superseded_by"]]
  if not live:
    return None
  unsigned = sum(not account["signed_off_through"] or account["signed_off_through"] < closing_day for account in live)
  message = (
    f"{unsigned} av {len(live)} balanskonton är inte signerade per balansdagen {closing_day}. "
    + "Bokslutsbilagorna samlar avstämning, underlag och signering per konto."
    if unsigned
    else f"Alla {len(live)} balanskonton är signerade per balansdagen {closing_day}. Bokslutsbilagorna kan skrivas ut."
  )
  return {"code": "bilagor_unsigned", "severity": "warning" if unsigned else "info", "message": message, "href": "/reports/bokslutsbilagor"}


async def _asset_register_reminder(session: AsyncSession, company_id: UUID, period: ReadinessPeriod) -> BokslutReminder | None:
  differences = await asset_register_differences(session, company_id, fiscal_period_id=period["id"], period_end=period["period_end"])
  if not differences:
    return None
  named = "; ".join(
    f"konto {each.account_number} har {format_currency(each.register_cost)} i registret och {format_currency(each.ledger_balance)} i bokföringen"
    for each in differences[:3]
  )
  more = f" (och {len(differences) - 3} konton till)" if len(differences) > 3 else ""
  return {
    "code": "asset_register_mismatch",
    "severity": "warning",
    "message": f"Anläggningsregistret stämmer inte med bokföringen: {named}{more}. "
    + "Avskrivningarna föreslås från registret: rätta registret eller bokföringen innan de bokförs.",
    "href": "/assets",
  }


async def _kapitalunderlag_reminder(session: AsyncSession, company_id: UUID, fiscal_period_id: str, entity_type: EntityType) -> BokslutReminder | None:
  preview = await compute_ef_declaration_preview(session, company_id, fiscal_period_id, {"entityType": entity_type})
  if preview["bookedSurplus"] <= _RANTEFORDELNING_SPARRBELOPP:
    return None
  return {
    "code": "ef_kapitalunderlag_missing",
    "severity": "warning",
    "message": "Kapitalunderlag (IB eget kapital) saknas: räntefördelning beräknas inte. " + "Fyll i på dispositionssteget för att utnyttja skattefördelen.",
  }


async def _fiscal_year_gap_warnings(session: AsyncSession, company_id: UUID) -> list[str]:
  """A missing räkenskapsår anywhere in the chain warns on every bokslut: balances do not roll across a hole."""
  return [describe_fiscal_year_gap(gap) for gap in find_fiscal_year_gaps(await repository.fiscal_year_chain(session, company_id))]


async def _period(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> ReadinessPeriod:
  """Refuses with PERIOD_NOT_FOUND when the company has no such period: a tab left open after switching company, a period removed
  since, an id that is no uuid."""
  from api.bookkeeping.period_service import fetch_period  # which imports closing's service

  try:
    row = await fetch_period(session, company_id, fiscal_period_id)
  except DBAPIError as error:
    raise RuntimeError(f"Fiscal period read failed: {pg_error_message(error)}") from error
  if row is None:
    raise coded_refusal("PERIOD_NOT_FOUND", "Fiscal period not found")
  return {
    "id": row["id"],
    "name": row["name"],
    "period_start": row["period_start"],
    "period_end": row["period_end"],
    "is_closed": row["is_closed"],
    "locked_at": row["locked_at"],
    "closing_entry_id": row["closing_entry_id"],
  }


async def build_bokslut_readiness_report(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str) -> BokslutReadinessReport:
  from api.bookkeeping.year_end_service import validate_year_end_readiness  # which imports closing's service

  async def advisory[Read](what: str, read: Awaitable[Read]) -> Read | None:
    return await _advisory(session, what, company_id, fiscal_period_id, read)

  period = await _period(session, company_id, fiscal_period_id)
  validation = await validate_year_end_readiness(session, company_id, user_id, fiscal_period_id)
  settings = await advisory("company settings read", settings_repository.readiness_settings(session, company_id))
  entity_type = await resolve_company_entity_type(session, company_id, settings.entity_type if settings else None)

  reconciliation = await advisory("bank reconciliation", _bank_snapshot(session, company_id, period))
  booked_twice = await advisory("bank rows booked twice", bank_rows_booked_twice(session, company_id, fiscal_period_id))
  found: list[BokslutReminder | None] = [
    _bank_reminder(reconciliation) if reconciliation else None,
    _booked_twice_reminder(booked_twice) if booked_twice else None,
  ]
  # Under kontantmetoden open invoices are not on 1510/2440 before the year-end cut-off, so the tie-outs would always differ.
  if settings is None or settings.accounting_method == "accrual":
    receivables = await advisory("AR tie-out (kundreskontra vs 1510)", reports.generate_ar_reconciliation(session, company_id, fiscal_period_id))
    payables = await advisory("AP tie-out (leverantörsreskontra vs 2440)", reports.generate_supplier_reconciliation(session, company_id, fiscal_period_id))
    found += [_tie_out_reminder(tie_out, result) for tie_out, result in ((_RECEIVABLES, receivables), (_PAYABLES, payables)) if result]
  found.append(await advisory("bilagor reminder", _sign_off_reminder(session, company_id, period)))
  found.append(await advisory("asset register reminder", _asset_register_reminder(session, company_id, period)))
  if files_income_return(entity_type) == "NE":
    found.append(await advisory("EF declaration preview", _kapitalunderlag_reminder(session, company_id, fiscal_period_id, entity_type)))
  gap_warnings = await advisory("fiscal year gap check", _fiscal_year_gap_warnings(session, company_id))
  holds_imported_history = await advisory("imported history read", repository.holds_imported_history(session, company_id, UUID(period["id"])))

  return {
    "ready": validation["ready"],
    "blockers": validation["errors"],
    "blockerItems": validation["blockers"],
    "warnings": [*validation["warnings"], *(gap_warnings or [])],
    "reminders": [reminder for reminder in found if reminder],
    "draftCount": validation["draftCount"],
    "unexplainedGapCount": len(validation["unexplainedGaps"]),
    "trialBalanceBalanced": validation["trialBalanceBalanced"],
    "reconciliation": reconciliation,
    "period": period,
    "entityType": entity_type,
    "holdsImportedHistory": bool(holds_imported_history),
    "rawValidation": validation,
  }
