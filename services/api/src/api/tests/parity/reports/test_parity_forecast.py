"""What each register projects into the liquidity forecast against Accounted's TypeScript (record_reports_forecast.py)."""

from datetime import datetime
from typing import Any

from api.reports.forecast_adapters.forecast_rows import forecast_row_flows
from api.reports.forecast_adapters.invoices import payable_flows, receivable_flows
from api.reports.forecast_adapters.opening import opening_from_bank_balances
from api.reports.forecast_adapters.payment_orders import payment_order_flows, skattekonto_payments_in_flight
from api.reports.forecast_adapters.recurring import recurring_flows
from api.reports.forecast_adapters.salary import salary_flows
from api.reports.forecast_adapters.tax import f_skatt_due_dates, tax_charges, tax_outflows
from api.reports.forecast_calendar import forecast_end
from api.reports.forecast_types import ForecastWindow


def _moment(value: str | None) -> datetime | None:
  return datetime.fromisoformat(value) if value else None


def _order(row: dict[str, Any]) -> dict[str, Any]:
  signing = row["signing"] and {**row["signing"], "signing_started_at": _moment(row["signing"]["signing_started_at"])}
  return {**row, "executed_at": _moment(row["executed_at"]), "matched_at": _moment(row["matched_at"]), "signing": signing}


def forecast_adapters(world: dict[str, Any]) -> dict[str, Any]:
  window: ForecastWindow = {"today": world["today"], "end": forecast_end(world["today"], world["weeks"])}
  now = datetime.fromisoformat(world["now"])
  opening = opening_from_bank_balances(world["accounts"], world["today"])
  queue = payment_order_flows([_order(row) for row in world["orders"]], window, opening.balance_times, now)
  salary = salary_flows(
    runs=world["runs"],
    basis_run=world["basisRun"],
    employees=world["employees"],
    pay_day=world["payDay"],
    avgifter_rate=world["avgifterRate"],
    covered=queue.covered_salary_runs,
    window=window,
  )
  in_flight = skattekonto_payments_in_flight(queue.skattekonto_orders, now, now)
  settings = {
    "vat_registered": world["vatRegistered"],
    "vat_taxable_base_over_40m": world["over40m"],
    "preliminary_tax_first_due_date": world["firstDue"],
  }
  due_dates = f_skatt_due_dates(window, settings)
  charges = tax_charges(
    synced=world["synced"],
    upcoming=world["upcoming"],
    f_skatt_monthly=world["fSkattMonthly"],
    f_skatt_dates=due_dates,
    vat=world["vat"],
    agi=world["agi"],
    salary_basis=salary.tax_basis,
    window=window,
  )
  recurring, recurring_caveats = recurring_flows(world["schedules"], world["vatRegistered"], window)
  rows, row_caveats = forecast_row_flows(world["rows"], window, world["pastOpenRows"])
  return {
    "window": window,
    "opening": opening.opening,
    "openingCaveats": opening.caveats,
    "receivables": receivable_flows(world["receivables"], window)._asdict(),
    "payables": payable_flows(world["payables"], queue.covered_supplier_invoices, window)._asdict(),
    "queue": {
      "flows": queue.flows,
      "caveats": queue.caveats,
      "supplierInvoices": queue.covered_supplier_invoices,
      "salaryRuns": queue.covered_salary_runs,
    },
    "inFlight": in_flight,
    "recurring": {"flows": recurring, "caveats": recurring_caveats},
    "rows": {"flows": rows, "caveats": row_caveats},
    "salary": {"flows": salary.flows, "taxBasis": salary.tax_basis, "caveats": salary.caveats},
    "dueDates": due_dates,
    "charges": charges,
    "taxes": tax_outflows(charges, float(world["saldo"]) + float(in_flight), window),
  }


def test_what_each_register_projects(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(forecast_adapters, parity_fixture("reports/forecast_adapters.expected.json.gz"))
