"""The 13-week liquidity forecast (port of src/lib/forecast/build.ts): where the company's bank balance is heading, day by day for 30
days and week by week for 13 ISO weeks, from everything the books and registers already know plus the forecast rows people and systems
add.

One adapter per source (forecast_adapters), each tagging its flows known, derived or forecast. Each krona counts once:

  - an invoice inside a payment order counts at the order's date, the rest of it at its due date;
  - a salary run counts once, as net pay on its payment date; its tax and avgifter leave through the skattekonto on the AGI's due date;
  - a tax charge is met first by the skattekonto saldo and the payments to it under way;
  - a forecast row linked to an invoice yields to the invoice;
  - paid invoices are not open, and rows dated before today leave the projection.

Read-only: a forecast never writes, and never touches the books. A source that cannot be read leaves its flows out and says so
(complete: False and a SOURCE_UNAVAILABLE caveat) rather than failing the whole forecast."""

from collections.abc import Awaitable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.money import round_ore, sum_ore
from api.reports.forecast_adapters.forecast_rows import forecast_row_flows, load_open_forecast_rows
from api.reports.forecast_adapters.invoices import load_payables_report, load_receivables_report, payable_flows, receivable_flows
from api.reports.forecast_adapters.opening import LoadedOpening, load_opening
from api.reports.forecast_adapters.payment_orders import load_payment_orders, payment_order_flows, skattekonto_payments_in_flight
from api.reports.forecast_adapters.recurring import load_recurring_schedules, recurring_flows
from api.reports.forecast_adapters.salary import LoadedSalaryInputs, SalaryTaxBasis, load_salary_inputs, salary_flows
from api.reports.forecast_adapters.tax import LoadedTaxInputs, TaxCharge, load_tax_inputs, tax_charges, tax_outflows
from api.reports.forecast_calendar import forecast_end
from api.reports.forecast_project import project_cash_forecast
from api.reports.forecast_types import CashFlow, CashForecast, ForecastCaveat, ForecastWindow, OverduePayable, OverdueReceivable

log = structlog.get_logger("cash-forecast")

DEFAULT_FORECAST_WEEKS = 13
MAX_FORECAST_WEEKS = 26

_SOURCE_NAMES = {
  "payment_orders": ("Betalningskön", "The payment queue"),
  "receivables": ("Kundfakturorna", "Customer invoices"),
  "payables": ("Leverantörsfakturorna", "Supplier invoices"),
  "salary": ("Lönerna", "Salaries"),
  "tax": ("Skatterna", "Taxes"),
  "recurring_invoices": ("De återkommande fakturorna", "Recurring invoices"),
  "forecast_rows": ("Prognosraderna", "Forecast rows"),
}
"""The sources a forecast reads, as SOURCE_UNAVAILABLE names them."""


@dataclass(frozen=True, slots=True)
class ForecastSources:
  """What each source answered; None when it could not be read."""

  payment_orders: list[dict[str, Any]] | None
  receivables: Mapping[str, Any] | None
  payables: Mapping[str, Any] | None
  salary: LoadedSalaryInputs | None
  tax: LoadedTaxInputs | None
  recurring_invoices: tuple[list[dict[str, Any]], bool] | None
  """The active schedules, and whether the company is VAT registered."""
  forecast_rows: tuple[list[dict[str, Any]], int] | None
  """The open rows inside the window, and how many lie before it."""


def _unavailable(source: str) -> ForecastCaveat:
  name_sv, name_en = _SOURCE_NAMES[source]
  return {
    "code": "SOURCE_UNAVAILABLE",
    "message_sv": f"{name_sv} kunde inte läsas och ingår inte i prognosen. Försök igen.",
    "message_en": f"{name_en} could not be read and are not in the forecast. Try again.",
  }


async def build_cash_forecast(session: AsyncSession, company_id: UUID | str, *, weeks: int | None = None, today: str | None = None) -> CashForecast:
  """buildCashForecast: the company's bank balance from `today` (Stockholm's by default) over `weeks` ISO weeks, the current week first
  (13 by default, at most 26)."""
  weeks = min(max(DEFAULT_FORECAST_WEEKS if weeks is None else weeks, 1), MAX_FORECAST_WEEKS)
  today = today or today_iso_stockholm()
  window: ForecastWindow = {"today": today, "end": forecast_end(today, weeks)}

  async def read[T](source: str, loading: Awaitable[T]) -> T | None:
    try:
      async with session.begin_nested():
        return await loading
    except Exception as error:
      log.warning("forecast source unavailable", companyId=str(company_id), source=source, error=str(error))
      return None

  # The opening balance is the one thing the forecast cannot do without.
  opening = await load_opening(session, company_id, today)
  sources = ForecastSources(
    payment_orders=await read("payment_orders", load_payment_orders(session, company_id, today)),
    receivables=await read("receivables", load_receivables_report(session, company_id)),
    payables=await read("payables", load_payables_report(session, company_id)),
    salary=await read("salary", load_salary_inputs(session, company_id, window)),
    tax=await read("tax", load_tax_inputs(session, company_id, window)),
    recurring_invoices=await read("recurring_invoices", load_recurring_schedules(session, company_id)),
    forecast_rows=await read("forecast_rows", load_open_forecast_rows(session, company_id, window)),
  )
  return compose_cash_forecast(opening, sources, window, weeks)


def compose_cash_forecast(opening: LoadedOpening, sources: ForecastSources, window: ForecastWindow, weeks: int, now: datetime | None = None) -> CashForecast:
  """The rules of buildCashForecast over what the loaders read: every source's flows, each krona once across them, projected. `now`: when
  the payments under way are judged."""
  unread = [source for source in _SOURCE_NAMES if getattr(sources, source) is None]
  caveats: list[ForecastCaveat] = [*opening.caveats, *map(_unavailable, unread)]
  flows: list[CashFlow] = []
  overdue_receivables: list[OverdueReceivable] = []
  overdue_payables: list[OverduePayable] = []

  queue = payment_order_flows(sources.payment_orders or [], window, opening.balance_times, now)
  flows += queue.flows
  caveats += queue.caveats

  if sources.receivables is not None:
    receivables = receivable_flows(sources.receivables, window)
    flows += receivables.flows
    caveats += receivables.caveats
    overdue_receivables = receivables.overdue
  if sources.payables is not None:
    payables = payable_flows(sources.payables, queue.covered_supplier_invoices, window)
    flows += payables.flows
    caveats += payables.caveats
    overdue_payables = payables.overdue

  salary_basis: dict[str, SalaryTaxBasis] = {}
  if (inputs := sources.salary) is not None:
    salary = salary_flows(
      runs=inputs.runs,
      basis_run=inputs.basis_run,
      employees=inputs.employees,
      pay_day=inputs.pay_day,
      avgifter_rate=inputs.avgifter_rate,
      covered=queue.covered_salary_runs,
      window=window,
    )
    flows += salary.flows
    caveats += [*inputs.caveats, *salary.caveats]
    salary_basis = salary.tax_basis

  if (tax := sources.tax) is not None:
    caveats += tax.caveats
    charges = tax_charges(
      synced=tax.synced,
      upcoming=tax.upcoming,
      f_skatt_monthly=tax.f_skatt_monthly,
      f_skatt_dates=tax.f_skatt_dates,
      vat=tax.vat,
      agi=tax.agi,
      salary_basis=salary_basis,
      window=window,
    )
    available = round_ore(tax.saldo + skattekonto_payments_in_flight(queue.skattekonto_orders, tax.snapshot_fetched_at, now))
    if available < 0:
      # A skattekonto in debt asks for the money now, before any new charge.
      debt: TaxCharge = {
        "due_date": window["today"],
        "amount": -available,
        "kind": "known",
        "source": "skattekonto",
        "estimate": False,
        "reference": None,
        "ref": {"type": "skattekonto", "id": "saldo"},
      }
      charges = [debt, *charges]
    flows += tax_outflows(charges, max(Decimal(0), available), window)

  if sources.recurring_invoices is not None:
    recurring, recurring_caveats = recurring_flows(*sources.recurring_invoices, window)
    flows += recurring
    caveats += recurring_caveats

  if sources.forecast_rows is not None:
    rows, past_open_rows = sources.forecast_rows
    row_flows, row_caveats = forecast_row_flows(rows, window, past_open_rows)
    flows += row_flows
    caveats += row_caveats

  projection = project_cash_forecast(window=window, weeks=weeks, opening=opening.opening["amount"], flows=flows)
  return {
    "currency": "SEK",
    "today": window["today"],
    "horizon": {"start": window["today"], "end": window["end"], "weeks": weeks},
    "opening": opening.opening,
    "days": projection.days,
    "weeks": projection.weeks,
    "lowest": projection.lowest,
    "closing": projection.closing,
    "flows": projection.flows,
    "overdue": {
      "receivables": {"total": sum_ore(i["amount"] for i in overdue_receivables), "invoices": overdue_receivables},
      "payables": {"total": sum_ore(i["amount"] for i in overdue_payables), "invoices": overdue_payables},
    },
    "complete": not unread,
    "caveats": caveats,
  }
