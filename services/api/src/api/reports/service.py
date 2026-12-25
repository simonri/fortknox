"""Report services. Stubs for the parts other modules need before reports is ported (PLAN 4.10)."""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.reports.ar_reconciliation import generate_ar_reconciliation
from api.reports.behandlingshistorik import generate_behandlingshistorik, resolve_user_labels_from_profiles
from api.reports.income_statement import generate_income_statement
from api.reports.kpi import calculate_cash_position, calculate_vat_liability
from api.reports.kpi_aggregates import build_opening_balances, build_trial_balance_rows, fetch_kpi_aggregates
from api.reports.ledger_as_of import parse_ledger_as_of_date
from api.reports.opening_balances import get_opening_balances
from api.reports.reskontra_payments import PaymentsAsOf, fetch_credited_after, fetch_payments_as_of, outstanding_as_of, resolve_outstanding_as_of
from api.reports.salary_journal import salary_journal_totals, to_salary_journal_row
from api.reports.supplier_reconciliation import generate_supplier_reconciliation
from api.reports.trial_balance import generate_trial_balance
from api.reports.vat_accounts import VAT_ACCOUNTS, VAT_INPUT_ACCOUNTS, VAT_OUTPUT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS
from api.reports.vat_declaration import (
  ACCOUNT_RUTA,
  compute_vat_declaration,
  customer_loss_vat_adjustment,
  load_vat_declaration_ledger,
  resolve_period_dates,
  rutor_from_totals,
)
from api.reports.xlsx_export import decimal_column, integer_column, report_to_workbook, text_column
from api.settings import settings

__all__ = [
  "ACCOUNT_RUTA",
  "PaymentsAsOf",
  "VAT_ACCOUNTS",
  "VAT_INPUT_ACCOUNTS",
  "VAT_OUTPUT_ACCOUNTS",
  "VAT_SETTLEMENT_NET_ACCOUNTS",
  "build_opening_balances",
  "build_trial_balance_rows",
  "calculate_cash_position",
  "calculate_vat_liability",
  "compute_vat_declaration",
  "customer_loss_vat_adjustment",
  "decimal_column",
  "fetch_credited_after",
  "fetch_kpi_aggregates",
  "fetch_payments_as_of",
  "generate_ar_reconciliation",
  "generate_behandlingshistorik",
  "generate_income_statement",
  "generate_supplier_reconciliation",
  "generate_trial_balance",
  "get_opening_balances",
  "integer_column",
  "load_vat_declaration_ledger",
  "outstanding_as_of",
  "parse_ledger_as_of_date",
  "report_to_workbook",
  "resolve_outstanding_as_of",
  "resolve_period_dates",
  "resolve_user_labels_from_profiles",
  "rutor_from_totals",
  "salary_journal_totals",
  "text_column",
  "to_salary_journal_row",
]


def current_app_version() -> str | None:
  """src/lib/reports/app-version.ts currentAppVersion (behaving stub until reports.api.02): the running software version,
  stamped on räkenskapsinformation that BFNAR 2013:2 p. 9.16 wants dated. The commit SHA's first 12 characters, None
  off a deploy. The deployed commit is FORTKNOX_RELEASE where Accounted read VERCEL_GIT_COMMIT_SHA."""
  return settings.RELEASE[:12] if settings.RELEASE else None


async def record_app_release(raw_version: str | None) -> str | None:
  """Record the running version in app_releases (BFNAR 2013:2 p. 9.16) if this process has not already. Never
  raises once ported; returns the 12-character version, None when unknown."""
  raise PortStub("src/lib/reports/app-releases.ts:recordAppRelease")


async def get_ledger_key_evidence(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """The get_ledger_key_evidence RPC (python_service, reports): hard keys (org, VAT, bankgiro, plusgiro, printed name)
  per ledger_key from documents linked to posted vouchers, as its JSON array of {key, docs, self_docs, orgs,
  vat_numbers, names, bankgiro, plusgiro}. Self-extracted documents (supplier org = own org) count only in self_docs."""
  raise PortStub("supabase/migrations:get_ledger_key_evidence (RPC called by src/lib/parties/suggest.ts:suggestPartiesForCompany)")


def sru_amount(amount: Any) -> str:
  """An SRU amount field: whole kronor, öre truncated (truncateToWholeKronor), as a string."""
  raise PortStub("src/lib/reports/sru/format.ts:sruAmount")


async def report_historical_cash_twin_repairs(session: AsyncSession, company_id: UUID | None, started_event_id: UUID | None) -> list[dict[str, Any]]:
  """The `report_historical_cash_twin_repairs(p_company_id, p_started_event_id)` RPC (db_objects: reports,
  python_service; called by src/lib/cash-accounts/heal-twins.ts), read-only: one inspect_historical_cash_twin_repair
  report per CashAccountTwinsMerged started event without a paired completion (every company when company_id is
  None). Naming a started event requires a company (22023)."""
  raise PortStub("function:report_historical_cash_twin_repairs")


async def inspect_historical_cash_twin_repair(session: AsyncSession, company_id: UUID, started_event_id: UUID) -> dict[str, Any]:
  """The `inspect_historical_cash_twin_repair(p_company_id, p_started_event_id)` RPC (db_objects: python_service,
  the helper of report_historical_cash_twin_repairs that moves with it, PLAN 4.1 step 5), read-only: classifies one
  started event against the current rows ('partial', 'consistent-with-completion', 'contradictory',
  'insufficient-evidence') with its issues, limitations and redacted retired-row facts. An unknown company or event
  is P0002."""
  raise PortStub("function:inspect_historical_cash_twin_repair")


async def get_dashboard_nav_flags(session: AsyncSession, company_id: UUID) -> dict[str, bool]:
  """src/lib/dashboard/nav-flags.ts getDashboardNavFlags: the nav-visibility booleans the dashboard layout hands the
  sidebar, `{"hasWebshop", "hasMileageTrips", "hasExpenseClaims"}`: the get_dashboard_nav_flags RPC (ported as
  api.common.dashboard_nav_flags) plus the expense_claims probe; an RPC error outside the fallback codes answers false
  for both RPC flags."""
  raise PortStub("src/lib/dashboard/nav-flags.ts:getDashboardNavFlags")


def ink2r_account_mappings() -> list[dict[str, Any]]:
  """src/lib/reports/ink2/account-mappings.ts INK2R_ACCOUNT_MAPPINGS: the INK2R posts with their `sruCode` and
  `accountRanges` ([{start, end, exclude?}])."""
  raise PortStub("src/lib/reports/ink2/account-mappings.ts:INK2R_ACCOUNT_MAPPINGS")


def is_account_in_mapping(account_number: str, mapping: dict[str, Any]) -> bool:
  """src/lib/reports/ink2/account-mappings.ts isAccountInMapping: the number falls in one of the mapping's ranges
  (string comparison) and is not one of that range's exclusions."""
  raise PortStub("src/lib/reports/ink2/account-mappings.ts:isAccountInMapping")


async def generate_vacation_liability(session: AsyncSession, company_id: UUID | str, as_of: str) -> dict[str, Any]:
  """src/lib/reports/vacation-liability.ts generateVacationLiability: the semesterlöneskuld per payroll runs; the
  result's `totals` carries `accruedAmount` and `accruedAvgifter`. Stub (PLAN 4.10) for reconciliation.api.01's manual
  accounts (the 2920/2940 specification)."""
  raise PortStub("src/lib/reports/vacation-liability.ts:generateVacationLiability")


async def generate_booked_vacation_spec(session: AsyncSession, company_id: UUID | str, as_of: str) -> dict[str, Any]:
  """src/lib/reports/vacation-liability.ts generateBookedVacationSpec: the booked specification of 2920/2940 per employee;
  `rows` are api.salary.vacation_liability_plan.BookedVacationSpecRow (employee_id, employee_name, accrued_amount,
  accrued_avgifter, liability_change_account). Stub (PLAN 4.10) for salary.api.11 (the semesterlöneskuld remeasurement)."""
  raise PortStub("src/lib/reports/vacation-liability.ts:generateBookedVacationSpec")


async def validate_balance_continuity(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> dict[str, Any]:
  """src/lib/reports/continuity-check.ts validateBalanceContinuity: {valid, discrepancies: [{account_number,
  previous_ub_net, current_ib_net, difference}]}, the period's IB entry against the previous period's UB."""
  raise PortStub("src/lib/reports/continuity-check.ts:validateBalanceContinuity")


def build_filed_amounts(rutor: Mapping[str, Any]) -> dict[str, Any]:
  """src/lib/reports/vat-manual-filing.ts buildFiledAmounts: {amounts, net}, every ruta truncated toward zero to whole
  kronor (SFF 2011:1261 22 kap. 1 §) and the recomputed ruta 49 net, signed (positive = att betala, negative = att
  återfå). Stub (PLAN 4.10) for platform.tests.08 (tests/pg/kontantmetod-cutoff-new-year-payment)."""
  raise PortStub("src/lib/reports/vat-manual-filing.ts:buildFiledAmounts")


def build_eskd_file(report: Any, options: Any) -> str:
  """src/lib/reports/vat-eskd-file.ts buildESkdFile: the momsdeklaration eSKD file; refuses an organisationsnummer
  org_number_key cannot read. Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/reports/vat-eskd-file.ts:buildESkdFile")


def eu_trade_in_rutor(rutor: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
  """src/lib/reports/eu-trade.ts euTradeInRutor (re-exported by lib/vat/eu-trade.ts): the EU-trade boxes ({ruta, amount}) that carry
  an amount, {purchases (20, 21, 37), sales (35, 38, 39)}. Stub (PLAN 4.10) for tenancy.delta.02."""
  raise PortStub("src/lib/reports/eu-trade.ts:euTradeInRutor")


def has_eu_trade(rutor: dict[str, Any]) -> bool:
  """src/lib/reports/eu-trade.ts hasEuTrade (behaving stub until reports.api.12, over eu_trade_in_rutor): True when any
  EU-trade box carries an amount. For tax.api.01 (the nightly helårsmoms pass)."""
  found = eu_trade_in_rutor(rutor)
  return bool(found["purchases"] or found["sales"])


def helarsmoms_has_eu_trade(setting: bool | None, books_show_eu_trade: bool) -> bool:
  """src/lib/reports/eu-trade.ts helarsmomsHasEuTrade (behaving stub until reports.api.12): whether a helårsmoms period
  has the earlier EU-trade due date: the company says it trades with other EU countries (vat_has_eu_trade), or the
  räkenskapsår's own rutor show it. For tax.api.01 (the deadline schedule)."""
  return setting is True or books_show_eu_trade


async def realise_forecast_rows(session: Any, company_id: str, arrived: list[dict[str, Any]]) -> dict[str, int]:
  """src/lib/forecast/realise.ts realiseForecastRows: mark the open liquidity forecast rows the arrived bank rows pay
  realised; answers `{checked, realised}`. Never books. Stub (PLAN 4.10), needed by events.api.03 (the forecast-realise
  consumer of transaction.synced)."""
  raise PortStub("src/lib/forecast/realise.ts:realiseForecastRows")


async def generate_ink2_declaration(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> dict[str, Any]:
  """src/lib/reports/ink2/ink2-engine.ts generateINK2Declaration: the declaration, its `ink2s` keyed by SRU code. Stub
  (PLAN 4.10), needed by bookkeeping.delta.24 (the loss-carryforward proposal reads it)."""
  raise PortStub("src/lib/reports/ink2/ink2-engine.ts:generateINK2Declaration")


async def generate_kassaflodesanalys_with_statement(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: str, *, include_previous_year: bool = False
) -> dict[str, Any]:
  """src/lib/reports/kassaflodesanalys.ts generateKassaflodesanalysWithStatement: the summary sections and the K3
  chapter 7 `statement`, whose previous_status says what the comparison column shows. Stub (PLAN 4.10), needed by
  bookkeeping.delta.24."""
  raise PortStub("src/lib/reports/kassaflodesanalys.ts:generateKassaflodesanalysWithStatement")
