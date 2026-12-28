"""The report services other modules call."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.reports.app_releases import record_app_release
from api.reports.app_version import current_app_version
from api.reports.ar_reconciliation import generate_ar_reconciliation
from api.reports.balance_sheet import generate_balance_sheet
from api.reports.behandlingshistorik import generate_behandlingshistorik, resolve_user_labels_from_profiles
from api.reports.continuity_check import validate_balance_continuity
from api.reports.eu_trade import eu_trade_in_rutor, has_eu_trade, helarsmoms_has_eu_trade
from api.reports.forecast_realise import realise_forecast_rows
from api.reports.income_statement import generate_income_statement
from api.reports.kassaflodesanalys import generate_kassaflodesanalys, generate_kassaflodesanalys_with_statement
from api.reports.kpi import calculate_cash_position, calculate_vat_liability
from api.reports.kpi_aggregates import build_opening_balances, build_trial_balance_rows, fetch_kpi_aggregates
from api.reports.ledger_as_of import parse_ledger_as_of_date
from api.reports.nav_flags import get_dashboard_nav_flags
from api.reports.opening_balances import get_opening_balances
from api.reports.reskontra_payments import PaymentsAsOf, fetch_credited_after, fetch_payments_as_of, outstanding_as_of, resolve_outstanding_as_of
from api.reports.salary_journal import salary_journal_totals, to_salary_journal_row
from api.reports.supplier_reconciliation import generate_supplier_reconciliation
from api.reports.tax_adjustments import load_booked_tax_adjustments
from api.reports.trial_balance import fetch_trial_balance_chart, generate_trial_balance
from api.reports.vat_accounts import ACCOUNT_RUTA, VAT_ACCOUNTS, VAT_INPUT_ACCOUNTS, VAT_OUTPUT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS
from api.reports.vat_declaration import (
  compute_vat_declaration,
  customer_loss_vat_adjustment,
  load_vat_declaration_ledger,
  resolve_period_dates,
  rutor_from_totals,
)
from api.reports.vat_eskd_file import build_eskd_file
from api.reports.vat_manual_filing import build_filed_amounts, build_manual_filing_rows
from api.reports.xlsx_export import decimal_column, integer_column, report_to_workbook, text_column

__all__ = [
  "ACCOUNT_RUTA",
  "PaymentsAsOf",
  "VAT_ACCOUNTS",
  "VAT_INPUT_ACCOUNTS",
  "VAT_OUTPUT_ACCOUNTS",
  "VAT_SETTLEMENT_NET_ACCOUNTS",
  "build_eskd_file",
  "build_filed_amounts",
  "build_manual_filing_rows",
  "build_opening_balances",
  "build_trial_balance_rows",
  "calculate_cash_position",
  "calculate_vat_liability",
  "compute_vat_declaration",
  "current_app_version",
  "customer_loss_vat_adjustment",
  "decimal_column",
  "eu_trade_in_rutor",
  "fetch_credited_after",
  "fetch_kpi_aggregates",
  "fetch_payments_as_of",
  "fetch_trial_balance_chart",
  "generate_ar_reconciliation",
  "generate_balance_sheet",
  "generate_behandlingshistorik",
  "generate_income_statement",
  "generate_kassaflodesanalys",
  "generate_kassaflodesanalys_with_statement",
  "generate_supplier_reconciliation",
  "generate_trial_balance",
  "generate_vacation_liability",
  "get_dashboard_nav_flags",
  "get_ledger_key_evidence",
  "get_opening_balances",
  "has_eu_trade",
  "helarsmoms_has_eu_trade",
  "inspect_historical_cash_twin_repair",
  "integer_column",
  "load_booked_tax_adjustments",
  "load_vat_declaration_ledger",
  "outstanding_as_of",
  "parse_ledger_as_of_date",
  "realise_forecast_rows",
  "record_app_release",
  "report_historical_cash_twin_repairs",
  "report_to_workbook",
  "resolve_outstanding_as_of",
  "resolve_period_dates",
  "resolve_user_labels_from_profiles",
  "rutor_from_totals",
  "salary_journal_totals",
  "text_column",
  "to_salary_journal_row",
  "validate_balance_continuity",
]


async def generate_vacation_liability(session: AsyncSession, company_id: UUID | str, as_of: str) -> dict[str, Any]:
  # Its valuation reads the salary module, whose posting imports the engine, which imports this module.
  from api.reports import vacation_liability

  return await vacation_liability.generate_vacation_liability(session, company_id, as_of)


async def get_ledger_key_evidence(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  # The parties' suggestions, which key the descriptions, import this module.
  from api.reports import ledger_key_evidence

  return await ledger_key_evidence.get_ledger_key_evidence(session, company_id)


async def report_historical_cash_twin_repairs(session: AsyncSession, company_id: UUID | None, started_event_id: UUID | None) -> list[dict[str, Any]]:
  # Its caller, the cash accounts' twin repair, imports this module.
  from api.reports import cash_twin_recovery

  return await cash_twin_recovery.report_historical_cash_twin_repairs(session, company_id, started_event_id)


async def inspect_historical_cash_twin_repair(session: AsyncSession, company_id: UUID, started_event_id: UUID) -> dict[str, Any]:
  from api.reports import cash_twin_recovery

  return await cash_twin_recovery.inspect_historical_cash_twin_repair(session, company_id, started_event_id)
