"""Report services. Stubs for the parts other modules need before reports is ported (PLAN 4.10)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.settings import settings


def current_app_version() -> str | None:
  """src/lib/reports/app-version.ts currentAppVersion (behaving stub until reports.api.02): the running software version,
  stamped on räkenskapsinformation that BFNAR 2013:2 p. 9.16 wants dated. The commit SHA's first 12 characters, None
  off a deploy. The deployed commit is FORTKNOX_RELEASE where Accounted read VERCEL_GIT_COMMIT_SHA."""
  return settings.RELEASE[:12] if settings.RELEASE else None


async def record_app_release(raw_version: str | None) -> str | None:
  """Record the running version in app_releases (BFNAR 2013:2 p. 9.16) if this process has not already. Never
  raises once ported; returns the 12-character version, None when unknown."""
  raise PortStub("src/lib/reports/app-releases.ts:recordAppRelease")


async def report_to_workbook(sheets: list[dict[str, Any]], *, book_type: Literal["xlsx", "csv"] = "xlsx") -> bytes:
  """src/lib/reports/xlsx-export.ts reportToWorkbook: the xlsx bytes of a report's sheets ({name, columns, rows,
  map_row}), loading the workbook library only when one is built; 'csv' writes the first sheet alone, without a BOM.
  Stub (PLAN 4.10), needed by platform.delta.01 (heavy-libraries-on-demand.test.ts) and import_export.api.06."""
  raise PortStub("src/lib/reports/xlsx-export.ts:reportToWorkbook")


@dataclass(frozen=True, slots=True)
class ReservedSieDimension:
  name: str
  parent: int | None = None


SIE_RESERVED_DIMENSIONS: Final[Mapping[int, ReservedSieDimension]] = {
  1: ReservedSieDimension("Kostnadsställe"),
  2: ReservedSieDimension("Kostnadsbärare", parent=1),
  6: ReservedSieDimension("Projekt"),
  7: ReservedSieDimension("Anställd"),
  8: ReservedSieDimension("Kund"),
  9: ReservedSieDimension("Leverantör"),
  10: ReservedSieDimension("Faktura"),
}
"""src/lib/reports/sie-export.ts SIE_RESERVED_DIMENSIONS (owner-value stub, RULINGS 1), needed by import_export.api.09."""


async def generate_sie_export(session: AsyncSession, company_id: UUID | str, options: Mapping[str, Any]) -> str:
  """src/lib/reports/sie-export.ts generateSIEExport: a fiscal year as SIE 4 text; `options` is the TS SIEExportOptions
  ({fiscal_period_id, company_name, org_number, program_name, ...}). Stub (PLAN 4.10), needed by import_export.api.09's
  round-trip test."""
  raise PortStub("src/lib/reports/sie-export.ts:generateSIEExport")


UTF8_BOM: Final = "\ufeff"
"""src/lib/reports/xlsx-export.ts UTF8_BOM (owner-value stub, RULINGS 1): put first so that Excel reads å, ä and ö."""


def export_filename(slug: str, company_name: str, export_date: str, ext: Literal["xlsx", "csv"]) -> str:
  """src/lib/reports/xlsx-export.ts exportFilename: `<slug>-<company slug>-<YYYYMMDD>.<ext>`. Stub (PLAN 4.10), needed by
  import_export.api.06 (the register exports)."""
  raise PortStub("src/lib/reports/xlsx-export.ts:exportFilename")


async def get_ledger_key_evidence(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """The get_ledger_key_evidence RPC (python_service, reports): hard keys (org, VAT, bankgiro, plusgiro, printed name)
  per ledger_key from documents linked to posted vouchers, as its JSON array of {key, docs, self_docs, orgs,
  vat_numbers, names, bankgiro, plusgiro}. Self-extracted documents (supplier org = own org) count only in self_docs."""
  raise PortStub("supabase/migrations:get_ledger_key_evidence (RPC called by src/lib/parties/suggest.ts:suggestPartiesForCompany)")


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


async def generate_income_statement(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> dict[str, Any]:
  """src/lib/reports/income-statement.ts generateIncomeStatement: the resultaträkning for the period, with
  `net_result` (year_end-sourced dispositions excluded)."""
  raise PortStub("src/lib/reports/income-statement.ts:generateIncomeStatement")


async def generate_trial_balance(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: str, *, closing_entry: str = "exclude", to_date: str | None = None
) -> dict[str, Any]:
  """src/lib/reports/trial-balance.ts generateTrialBalance: {rows, totalDebit, totalCredit, isBalanced}; each row has
  account_number, account_name, account_class and the opening/period/closing debit and credit (numbers).
  `closing_entry` is the ClosingEntryMode ('include' counts the period's year-end closing entry); `to_date` (the
  options' toDate) ends the period movement at that date (reconciliation.api.01's manual accounts)."""
  raise PortStub("src/lib/reports/trial-balance.ts:generateTrialBalance")


async def generate_balance_sheet(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> dict[str, Any]:
  """src/lib/reports/balance-sheet.ts generateBalanceSheet: {asset_sections, equity_liability_sections, ...} with the TS's keys. Stub
  (PLAN 4.10) for closing.api.03's snapshot of the balance sheet over three years of books."""
  raise PortStub("src/lib/reports/balance-sheet.ts:generateBalanceSheet")


async def load_booked_tax_adjustments(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: str, form: str, trial_balance_rows: Sequence[Mapping[str, Any]] | None = None
) -> dict[str, Any]:
  """src/lib/reports/tax-adjustments.ts loadBookedTaxAdjustments: the adjustments a form without an underskottsregister files,
  detected from the exclude-final trial balance (its own when no rows are passed) and the year's saved choices.
  {items, nonDeductibleExpenses, nonTaxableIncome, deficitCarryforward, financialWriteDowns, dividends}, amounts as Decimal;
  each item: {sourceKey, source, adjustmentType, description, accountNumber, amount, included}."""
  raise PortStub("src/lib/reports/tax-adjustments.ts:loadBookedTaxAdjustments")


async def generate_ar_reconciliation(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> dict[str, Any]:
  """src/lib/reports/ar-reconciliation.ts generateARReconciliation: the customer ledger against 1510; the result
  carries `ar_ledger_total` (open invoices in SEK) and `unconverted_fx_count`. Stub (PLAN 4.10) for
  reconciliation.api.01's manual accounts (the 1510 specification)."""
  raise PortStub("src/lib/reports/ar-reconciliation.ts:generateARReconciliation")


async def generate_supplier_reconciliation(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> dict[str, Any]:
  """src/lib/reports/supplier-reconciliation.ts generateReconciliation: the supplier ledger against 2440; the result
  carries `supplier_ledger_total` and `unconverted_fx_count`. Stub (PLAN 4.10) for reconciliation.api.01's manual
  accounts (the 2440 specification)."""
  raise PortStub("src/lib/reports/supplier-reconciliation.ts:generateReconciliation")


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


async def get_opening_balances(
  session: AsyncSession, company_id: UUID | str, period: dict[str, Any] | None, *, dimensions: dict[str, str] | None = None
) -> dict[str, Any]:
  """src/lib/reports/opening-balances.ts getOpeningBalances: {balances: {account_number: {debit, credit}}, obEntryId}
  from the period's opening_balance entry, or the prior posted history when none is set."""
  raise PortStub("src/lib/reports/opening-balances.ts:getOpeningBalances")


async def fetch_credited_after(session: AsyncSession, table: str, company_id: UUID | str, as_of_date: str) -> set[str]:
  """src/lib/reports/reskontra-payments.ts fetchCreditedAfter: the invoices a kreditfaktura dated after `as_of_date`
  credited."""
  raise PortStub("src/lib/reports/reskontra-payments.ts:fetchCreditedAfter")


def resolve_outstanding_as_of(invoice: dict[str, Any], total: Decimal, live_outstanding: Decimal, payments: PaymentsAsOf, as_of_date: str) -> dict[str, Any]:
  """src/lib/reports/reskontra-payments.ts resolveOutstandingAsOf: {outstanding, basis}, basis 'payment_rows' |
  'paid_at' | 'credit_note' | 'assumed'."""
  raise PortStub("src/lib/reports/reskontra-payments.ts:resolveOutstandingAsOf")


async def resolve_user_labels_from_profiles(session: AsyncSession, user_ids: list[str], company_id: UUID | str) -> dict[str, str]:
  """src/lib/reports/behandlingshistorik.ts resolveUserLabelsFromProfiles: each user's label (email, else full name)
  by user id, for the users that have one; an id without one is looked up in rattelse_actor_names next, the name
  erasure kept for this company only (BFL 5 kap. 5 §, 7 kap. 2 §). Stub (PLAN 4.10) for bookkeeping.api.02's rättelse log."""
  raise PortStub("src/lib/reports/behandlingshistorik.ts:resolveUserLabelsFromProfiles")


# src/lib/reports/vat-declaration.ts:ACCOUNT_RUTA (owner value stub, RULINGS 1: copied verbatim for bookkeeping.api.06's
# goods-delivery test, pinned by tests/parity/bookkeeping/test_parity_invoice_lines.py against
# api06_owner_values.expected.json.gz): the momsdeklaration box and natural side of each VAT/revenue account, in the TS
# object's iteration order (integer keys ascending).
ACCOUNT_RUTA: dict[str, dict[str, str]] = {
  "2610": {"box": "ruta10", "side": "credit"},
  "2611": {"box": "ruta10", "side": "credit"},
  "2612": {"box": "ruta10", "side": "credit"},
  "2613": {"box": "ruta10", "side": "credit"},
  "2614": {"box": "ruta30", "side": "credit"},
  "2615": {"box": "ruta60", "side": "credit"},
  "2616": {"box": "ruta10", "side": "credit"},
  "2620": {"box": "ruta11", "side": "credit"},
  "2621": {"box": "ruta11", "side": "credit"},
  "2622": {"box": "ruta11", "side": "credit"},
  "2623": {"box": "ruta11", "side": "credit"},
  "2624": {"box": "ruta31", "side": "credit"},
  "2625": {"box": "ruta61", "side": "credit"},
  "2626": {"box": "ruta11", "side": "credit"},
  "2630": {"box": "ruta12", "side": "credit"},
  "2631": {"box": "ruta12", "side": "credit"},
  "2632": {"box": "ruta12", "side": "credit"},
  "2633": {"box": "ruta12", "side": "credit"},
  "2634": {"box": "ruta32", "side": "credit"},
  "2635": {"box": "ruta62", "side": "credit"},
  "2636": {"box": "ruta12", "side": "credit"},
  "2640": {"box": "ruta48", "side": "debit"},
  "2641": {"box": "ruta48", "side": "debit"},
  "2642": {"box": "ruta48", "side": "debit"},
  "2645": {"box": "ruta48", "side": "debit"},
  "2646": {"box": "ruta48", "side": "debit"},
  "2647": {"box": "ruta48", "side": "debit"},
  "2649": {"box": "ruta48", "side": "debit"},
  "3000": {"box": "ruta05", "side": "credit"},
  "3001": {"box": "ruta05", "side": "credit"},
  "3002": {"box": "ruta05", "side": "credit"},
  "3003": {"box": "ruta05", "side": "credit"},
  "3004": {"box": "ruta42", "side": "credit"},
  "3100": {"box": "ruta42", "side": "credit"},
  "3105": {"box": "ruta36", "side": "credit"},
  "3107": {"box": "ruta38", "side": "credit"},
  "3108": {"box": "ruta35", "side": "credit"},
  "3231": {"box": "ruta41", "side": "credit"},
  "3232": {"box": "ruta41", "side": "credit"},
  "3233": {"box": "ruta41", "side": "credit"},
  "3305": {"box": "ruta40", "side": "credit"},
  "3308": {"box": "ruta39", "side": "credit"},
  "3401": {"box": "ruta06", "side": "credit"},
  "3402": {"box": "ruta06", "side": "credit"},
  "3403": {"box": "ruta06", "side": "credit"},
  "3404": {"box": "ruta42", "side": "credit"},
  "3913": {"box": "ruta08", "side": "credit"},
  "3980": {"box": "ruta42", "side": "credit"},
  "3994": {"box": "ruta42", "side": "credit"},
  "4415": {"box": "ruta23", "side": "debit"},
  "4416": {"box": "ruta23", "side": "debit"},
  "4417": {"box": "ruta23", "side": "debit"},
  "4425": {"box": "ruta24", "side": "debit"},
  "4426": {"box": "ruta24", "side": "debit"},
  "4427": {"box": "ruta24", "side": "debit"},
  "4512": {"box": "ruta37", "side": "debit"},
  "4515": {"box": "ruta20", "side": "debit"},
  "4516": {"box": "ruta20", "side": "debit"},
  "4517": {"box": "ruta20", "side": "debit"},
  "4531": {"box": "ruta22", "side": "debit"},
  "4532": {"box": "ruta22", "side": "debit"},
  "4533": {"box": "ruta22", "side": "debit"},
  "4535": {"box": "ruta21", "side": "debit"},
  "4536": {"box": "ruta21", "side": "debit"},
  "4537": {"box": "ruta21", "side": "debit"},
  "4545": {"box": "ruta50", "side": "debit"},
  "4546": {"box": "ruta50", "side": "debit"},
  "4547": {"box": "ruta50", "side": "debit"},
}

# src/lib/reports/vat-declaration.ts VAT_ACCOUNTS, VAT_OUTPUT_ACCOUNTS, VAT_INPUT_ACCOUNTS and
# VAT_SETTLEMENT_NET_ACCOUNTS (owner value stubs, RULINGS 1, copied verbatim at the f55bc8614 pin for platform.tests.08's
# kontantmetod-cutoff-new-year-payment; pinned by tests/parity/platform/test_parity_owner_values_and_early_ports.py
# against kontantmetod_vat_owner_values.expected.json.gz). The TS derives the first three from ACCOUNT_RUTA; they are
# spelled out here because the ACCOUNT_RUTA above was copied at the previous pin (the vilande 2618/2628/2638/2648 left
# the rutor since, 3913 joined) and the reports port replaces both.
VAT_ACCOUNTS: list[str] = [
  *("2610", "2611", "2612", "2613", "2614", "2615", "2616", "2620", "2621", "2622", "2623", "2624", "2625", "2626"),
  *("2630", "2631", "2632", "2633", "2634", "2635", "2636", "2640", "2641", "2642", "2645", "2646", "2647", "2649"),
  *("3000", "3001", "3002", "3003", "3004", "3100", "3105", "3107", "3108", "3231", "3232", "3233", "3305", "3308"),
  *("3401", "3402", "3403", "3404", "3913", "3980", "3994", "4415", "4416", "4417", "4425", "4426", "4427", "4512"),
  *("4515", "4516", "4517", "4531", "4532", "4533", "4535", "4536", "4537", "4545", "4546", "4547"),
]
VAT_OUTPUT_ACCOUNTS: list[str] = [
  *("2610", "2611", "2612", "2613", "2614", "2615", "2616", "2620", "2621", "2622", "2623", "2624", "2625", "2626"),
  *("2630", "2631", "2632", "2633", "2634", "2635", "2636"),
]
VAT_INPUT_ACCOUNTS: list[str] = ["2640", "2641", "2642", "2645", "2646", "2647", "2649"]
VAT_SETTLEMENT_NET_ACCOUNTS: list[str] = ["2650", "1650"]


async def resolve_period_dates(
  session: AsyncSession, company_id: UUID | str, period_type: str, year: int, period: int, fiscal_period_id: UUID | str | None = None
) -> dict[str, Any]:
  """src/lib/reports/vat-declaration.ts resolvePeriodDates: the ISO dates a VAT period covers, {start, end, source}; a
  yearly one is the räkenskapsår ending in `year` (source "fiscal_period"), one not started only when nothing else ends
  there. Stub (PLAN 4.10) for vat.api.01 (period-selection-filed.test.ts)."""
  raise PortStub("src/lib/reports/vat-declaration.ts:resolvePeriodDates")


def rutor_from_totals(totals: Mapping[str, Mapping[str, Any]], dynamic_vat_accounts: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """src/lib/reports/vat-declaration.ts rutorFromTotals: the momsdeklaration rutor (ruta05 .. ruta49, each a number)
  from the per-account {debit, credit} totals get_vat_declaration_totals returns, each account read on its ACCOUNT_RUTA
  box and natural side (the dynamic ruta 05 accounts of a company with its own, when given). Stub (PLAN 4.10) for
  platform.tests.08 (tests/pg/kontantmetod-cutoff-new-year-payment)."""
  raise PortStub("src/lib/reports/vat-declaration.ts:rutorFromTotals")


def customer_loss_vat_adjustment(rows: Sequence[Mapping[str, Any]]) -> dict[str, Decimal]:
  """src/lib/reports/vat-declaration.ts customerLossVatAdjustment: what the period's kundförlust decisions move ruta 05
  to 08 by ({ruta05 .. ruta08, base25, base12, base6, recovered_net}). Stub (PLAN 4.10) for parties.tests.02
  (tests/pg/customer-loss-recovery-ore)."""
  raise PortStub("src/lib/reports/vat-declaration.ts:customerLossVatAdjustment")


async def compute_vat_declaration(
  session: AsyncSession, company_id: UUID | str, period_type: str, year: int, period: int, *, fiscal_period_id: UUID | str | None = None
) -> dict[str, Any]:
  """src/lib/reports/vat-declaration.ts computeVatDeclaration: the momsdeklaration of a period from the books, {declaration: {rutor,
  period: {start, end}, ...}, ...}; a yearly period takes the bounds of the räkenskapsår `fiscal_period_id` names. Raises when it cannot
  be computed. Stub (PLAN 4.10) for banking.api.15 (what a filed declaration asks to have on the skattekonto)."""
  raise PortStub("src/lib/reports/vat-declaration.ts:computeVatDeclaration")


def build_filed_amounts(rutor: Mapping[str, Any]) -> dict[str, Any]:
  """src/lib/reports/vat-manual-filing.ts buildFiledAmounts: {amounts, net}, every ruta truncated toward zero to whole
  kronor (SFF 2011:1261 22 kap. 1 §) and the recomputed ruta 49 net, signed (positive = att betala, negative = att
  återfå). Stub (PLAN 4.10) for platform.tests.08 (tests/pg/kontantmetod-cutoff-new-year-payment)."""
  raise PortStub("src/lib/reports/vat-manual-filing.ts:buildFiledAmounts")


# src/lib/reports/xlsx-export.ts ColumnSpec: {"header": str, "format": "text" | "currency" | "decimal" | "date" |
# "integer" | "percent"}.
def text_column(header: str) -> dict[str, Any]:
  raise PortStub("src/lib/reports/xlsx-export.ts:textColumn")


def decimal_column(header: str) -> dict[str, Any]:
  raise PortStub("src/lib/reports/xlsx-export.ts:decimalColumn")


def integer_column(header: str) -> dict[str, Any]:
  raise PortStub("src/lib/reports/xlsx-export.ts:integerColumn")


def to_salary_journal_row(sre: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
  """One salary_run_employees row (with its `employee` embed: first_name, last_name, personnummer_last4,
  employment_type) as a lönejournal row (the SalaryJournalRow keys). The per-run bokföringsunderlag reads the same
  mapping."""
  raise PortStub("src/lib/reports/salary-journal.ts:toSalaryJournalRow")


def salary_journal_totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
  """The lönejournal's column totals, Math.round(x*100)/100 each."""
  raise PortStub("src/lib/reports/salary-journal.ts:salaryJournalTotals")


def parse_ledger_as_of_date(value: Any, now: Any = None) -> dict[str, Any]:
  """The as-of date of a reskontra request: a valid date within the Swedish year's tolerance, or the refusal."""
  raise PortStub("src/lib/reports/ledger-as-of.ts:parseLedgerAsOfDate")


def build_eskd_file(report: Any, options: Any) -> str:
  """src/lib/reports/vat-eskd-file.ts buildESkdFile: the momsdeklaration eSKD file; refuses an organisationsnummer
  org_number_key cannot read. Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/reports/vat-eskd-file.ts:buildESkdFile")


def build_manual_filing_rows(rutor: Mapping[str, Any]) -> list[dict[str, Any]]:
  """src/lib/reports/vat-manual-filing.ts buildManualFilingRows: the rutor a manual filer types in, as `{ruta, label, amount,
  isNet?}` with ruta 49 last (its amount absolute, the direction in the label). Stub (tests only: skatteverket.api.04's filed
  amounts parity)."""
  raise PortStub("src/lib/reports/vat-manual-filing.ts:buildManualFilingRows")


async def load_vat_declaration_ledger(session: AsyncSession, company_id: UUID | str, start: str, end: str) -> dict[str, Any]:
  """src/lib/reports/vat-declaration.ts loadVatDeclarationLedger: the momsdeklaration's ledger over [start, end]
  (`rutor` among its keys), read as the declaration reads it, the company's own momskoder included. Stub (PLAN 4.10)
  for tenancy.delta.02 (GET /settings/eu-trade-signal)."""
  raise PortStub("src/lib/reports/vat-declaration.ts:loadVatDeclarationLedger")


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


async def generate_behandlingshistorik(session: AsyncSession, company_id: UUID | str, *, period_id: UUID | str) -> dict[str, Any] | None:
  """src/lib/reports/behandlingshistorik.ts generateBehandlingshistorik: the behandlingshistorik report of a fiscal
  period (`events`: code, category, event, object, actor). Stub (PLAN 4.10), needed by platform.tests.07 (grants exit
  check)."""
  raise PortStub("src/lib/reports/behandlingshistorik.ts:generateBehandlingshistorik")


async def generate_kassaflodesanalys_with_statement(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: str, *, include_previous_year: bool = False
) -> dict[str, Any]:
  """src/lib/reports/kassaflodesanalys.ts generateKassaflodesanalysWithStatement: the summary sections and the K3
  chapter 7 `statement`, whose previous_status says what the comparison column shows. Stub (PLAN 4.10), needed by
  bookkeeping.delta.24."""
  raise PortStub("src/lib/reports/kassaflodesanalys.ts:generateKassaflodesanalysWithStatement")


async def generate_kassaflodesanalys(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> dict[str, Any]:
  """src/lib/reports/kassaflodesanalys.ts generateKassaflodesanalys: the summary sections alone, the shape the K3
  årsredovisning reads; raises CashFlowTaxAllocationError when income tax cannot be told from other taxes. Stub (PLAN
  4.10), needed by closing.api.02."""
  raise PortStub("src/lib/reports/kassaflodesanalys.ts:generateKassaflodesanalys")


async def find_untransferred_results(session: AsyncSession, company_id: UUID | str, *, before_period_start: str | None = None) -> list[dict[str, Any]]:
  """src/lib/reports/imbalance-diagnosis.ts findUntransferredResults: the periods (starting before `before_period_start`)
  whose result was never moved to equity, `{period_name, pl_net, ...}` each. Stub, needed by import_export.api.11."""
  raise PortStub("src/lib/reports/imbalance-diagnosis.ts:findUntransferredResults")
