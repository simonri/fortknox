"""What each register projects into the liquidity forecast, the whole forecast, and what arriving bank rows realise of it, against
Accounted's TypeScript (record_reports_forecast.py)."""

from datetime import datetime
from decimal import Decimal
from typing import Any

from api.money import round_ore
from api.reports.forecast_adapters.forecast_rows import forecast_row_flows
from api.reports.forecast_adapters.invoices import payable_flows, receivable_flows
from api.reports.forecast_adapters.opening import LoadedOpening, opening_from_bank_balances
from api.reports.forecast_adapters.payment_orders import payment_order_flows, skattekonto_payments_in_flight
from api.reports.forecast_adapters.recurring import recurring_flows
from api.reports.forecast_adapters.salary import LoadedSalaryInputs, salary_flows
from api.reports.forecast_adapters.tax import LoadedTaxInputs, f_skatt_due_dates, tax_charges, tax_outflows
from api.reports.forecast_build import DEFAULT_FORECAST_WEEKS, MAX_FORECAST_WEEKS, ForecastSources, compose_cash_forecast
from api.reports.forecast_calendar import forecast_end
from api.reports.forecast_realise import pick_realisations
from api.reports.forecast_types import ForecastOpening, ForecastWindow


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


def cash_forecast(world: dict[str, Any]) -> Any:
  """build_cash_forecast with the loaders' answers from the case, as reports_forecast_oracle.ts gives them to build.ts."""
  weeks = min(max(DEFAULT_FORECAST_WEEKS if world["weeks"] is None else world["weeks"], 1), MAX_FORECAST_WEEKS)
  today, now, synced = world["today"], datetime.fromisoformat(world["now"]), world["synced"]
  bank = opening_from_bank_balances(world["accounts"], today)
  unknown: ForecastOpening = {"amount": Decimal(0), "source": "unknown", "as_of": None, "age_days": None, "accounts": []}
  settings = {
    "vat_registered": world["vatRegistered"],
    "vat_taxable_base_over_40m": world["over40m"],
    "preliminary_tax_first_due_date": world["firstDue"],
  }
  answers: dict[str, Any] = {
    "payment_orders": [_order(row) for row in world["orders"]],
    "receivables": world["receivables"],
    "payables": world["payables"],
    "salary": LoadedSalaryInputs(world["runs"], world["basisRun"], world["employees"], world["payDay"], world["avgifterRate"], []),
    "tax": LoadedTaxInputs(
      synced=synced,
      saldo=round_ore(world["saldo"]) if synced else Decimal(0),
      snapshot_fetched_at=now if synced else None,
      upcoming=world["upcoming"],
      f_skatt_monthly=world["fSkattMonthly"],
      f_skatt_dates=f_skatt_due_dates({"today": today, "end": forecast_end(today, MAX_FORECAST_WEEKS)}, settings),
      vat=world["vat"],
      agi=world["agi"],
      caveats=[],
    ),
    "recurring_invoices": (world["schedules"], world["vatRegistered"]),
    "forecast_rows": (world["rows"], world["pastOpenRows"]),
  }
  sources = ForecastSources(**{**answers, **dict.fromkeys(world["unread"])})
  opening = LoadedOpening(bank.opening or unknown, bank.caveats, bank.balance_times)
  return compose_cash_forecast(opening, sources, {"today": today, "end": forecast_end(today, weeks)}, weeks, now)


def test_the_whole_forecast(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(cash_forecast, parity_fixture("reports/cash_forecast.expected.json.gz"))


def realisations(rows: list[dict[str, Any]], bank_rows: list[dict[str, Any]], used: list[str]) -> list[dict[str, str]]:
  picks = pick_realisations(rows, bank_rows, used)
  return [{"cashForecastRowId": p.cash_forecast_row_id, "transactionId": p.transaction_id, "basis": p.basis} for p in picks]


def test_which_bank_row_realises_which_forecast_row(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(realisations, parity_fixture("reports/forecast_realisations.expected.json.gz"))
