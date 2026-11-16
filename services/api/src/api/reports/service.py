"""Report services. Stubs for the parts other modules need before reports is ported (PLAN 4.10)."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def record_app_release(raw_version: str | None) -> str | None:
  """Record the running version in app_releases (BFNAR 2013:2 p. 9.16) if this process has not already. Never
  raises once ported; returns the 12-character version, None when unknown."""
  raise PortStub("src/lib/reports/app-releases.ts:recordAppRelease")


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


async def fetch_kpi_aggregates(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, opening_balance_entry_id: UUID | str | None) -> Any:
  """One fiscal period's KPI aggregates through the get_kpi_report_aggregates RPC (KpiAggregates: `tb` account sums,
  `monthly` buckets of {year, month (1-based), income, expenses}, ...). Raises on a failed read."""
  raise PortStub("src/lib/reports/kpi-aggregates.ts:fetchKpiAggregates")


def build_opening_balances(aggregates: Any, prior_rows: list[dict[str, Any]] | None) -> Any:
  """The opening balances of a period: its OB entry's sums, else the prior-period rows (compute_prior_opening_balances)."""
  raise PortStub("src/lib/reports/kpi-aggregates.ts:buildOpeningBalances")


def build_trial_balance_rows(opening_balances: Any, tb: Any, account_names: dict[str, str]) -> list[Any]:
  """Trial balance rows (TrialBalanceRow) from opening balances and period sums."""
  raise PortStub("src/lib/reports/kpi-aggregates.ts:buildTrialBalanceRows")


def calculate_cash_position(rows: list[Any], accounts: list[str] | None = None) -> float:
  """Closing balance of the 19xx (or the given) accounts."""
  raise PortStub("src/lib/reports/kpi.ts:calculateCashPosition")


def calculate_vat_liability(rows: list[Any]) -> float:
  """Net 26xx position, positive = att betala (mirrors ruta 49)."""
  raise PortStub("src/lib/reports/kpi.ts:calculateVatLiability")


async def get_dashboard_nav_flags(session: AsyncSession, company_id: UUID) -> dict[str, bool]:
  """src/lib/dashboard/nav-flags.ts getDashboardNavFlags: the nav-visibility booleans the dashboard layout hands the
  sidebar, `{"hasWebshop", "hasMileageTrips", "hasExpenseClaims"}`: the get_dashboard_nav_flags RPC (ported as
  api.common.dashboard_nav_flags) plus the expense_claims probe; an RPC error outside the fallback codes answers false
  for both RPC flags."""
  raise PortStub("src/lib/dashboard/nav-flags.ts:getDashboardNavFlags")


@dataclass(frozen=True, slots=True)
class OpeningBalances:
  """src/lib/reports/opening-balances.ts getOpeningBalances' result: per account `{debit, credit}` (Decimal) and the
  opening-balance entry id the caller excludes from its period activity."""

  balances: dict[str, dict[str, Decimal]]
  ob_entry_id: UUID | None


async def get_opening_balances(
  session: AsyncSession, company_id: UUID, period: dict[str, Any] | None, *, dimensions: dict[str, str] | None = None
) -> OpeningBalances:
  """The IB of a fiscal period (`period`: {period_start, opening_balance_entry_id}): the opening-balance entry's
  lines when there is one, else the prior history's balance-sheet sums; SIE-imported and year-end-closed companies
  behave identically."""
  raise PortStub("src/lib/reports/opening-balances.ts:getOpeningBalances")


def ink2r_account_mappings() -> list[dict[str, Any]]:
  """src/lib/reports/ink2/account-mappings.ts INK2R_ACCOUNT_MAPPINGS: the INK2R posts with their `sruCode` and
  `accountRanges` ([{start, end, exclude?}])."""
  raise PortStub("src/lib/reports/ink2/account-mappings.ts:INK2R_ACCOUNT_MAPPINGS")


def is_account_in_mapping(account_number: str, mapping: dict[str, Any]) -> bool:
  """src/lib/reports/ink2/account-mappings.ts isAccountInMapping: the number falls in one of the mapping's ranges
  (string comparison) and is not one of that range's exclusions."""
  raise PortStub("src/lib/reports/ink2/account-mappings.ts:isAccountInMapping")


# src/lib/reports/reskontra-payments.ts (reports.api.07): the as-of-date reskontra reconstruction the balansdagen
# currency revaluation (ledger, api.currency.revaluation) measures its population with.


@dataclass(frozen=True, slots=True)
class PaymentsAsOf:
  """PaymentsAsOf: `paid_through` sums each invoice's payment rows dated on or before the as-of date (invoice
  currency, a roundOre running sum); `has_rows` marks invoices with ANY payment rows (any date); `credited_after` is the
  optional set of invoices a kreditfaktura dated after the as-of date credited (fetchCreditedAfter)."""

  paid_through: dict[str, Decimal]
  has_rows: set[str]
  credited_after: frozenset[str] | None = None


async def fetch_payments_as_of(session: AsyncSession, table: str, invoice_id_column: str, company_id: UUID | str, as_of_date: str) -> PaymentsAsOf:
  """fetchPaymentsAsOf: the company's rows of `invoice_payments` / `supplier_invoice_payments` (keyed by
  `invoice_id` / `supplier_invoice_id`), aggregated per invoice (str id) as of `as_of_date` (inclusive)."""
  raise PortStub("src/lib/reports/reskontra-payments.ts:fetchPaymentsAsOf")


def outstanding_as_of(invoice: dict[str, Any], total: Decimal, live_outstanding: Decimal, payments: PaymentsAsOf, as_of_date: str) -> Decimal:
  """outstandingAsOf: an invoice's outstanding (invoice currency) as of the date. `invoice` carries `id` (str) and
  `paid_at`. Total minus the dated payment rows when it has any, else by paid_at, else a later kreditfaktura, else the
  live outstanding."""
  raise PortStub("src/lib/reports/reskontra-payments.ts:outstandingAsOf")


def today_iso_date() -> str:
  """todayIsoDate: the LOCAL calendar date (YYYY-MM-DD) that decides whether an as-of date needs historical
  reconstruction at all."""
  raise PortStub("src/lib/reports/reskontra-payments.ts:todayIsoDate")
