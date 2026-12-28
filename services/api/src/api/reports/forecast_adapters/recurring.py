"""Recurring invoices not created yet: every run of an active schedule inside the horizon becomes an invoice with the schedule's payment
terms, so its money is expected on run date + terms (port of src/lib/forecast/adapters/recurring.ts). A run that already happened
created an invoice, which counts as a receivable (invoices.py), and moved next_run_date past it, so no run counts twice.

The amount follows the cron's own rule (api.invoices.recurring_schedule_service): the line nets, VAT at the line's rate when the
customer's VAT treatment admits it and the customer's default otherwise, none when the company is not VAT-registered. Text rows carry
no amount. SEK schedules only (v1)."""

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.gross_split import net_vat
from api.common.dates import invoice_due_date, is_past_due
from api.currency.currency_utils import is_ledger_currency
from api.invoices.line_amounts import compute_line_net
from api.invoices.recurring_run_date import project_run_dates
from api.invoices.recurring_schedule_items import is_text_line
from api.invoices.vat_rules import get_article_vat_rate_adoption_set, get_vat_rules
from api.money import from_double, round_ore_double, to_double
from api.reports.forecast_adapters.repository import ForecastRepository
from api.reports.forecast_types import CashFlow, ForecastCaveat, ForecastWindow

_RUNS_AHEAD = 24


def recurring_run_total(schedule: Mapping[str, Any], vat_registered: bool) -> Decimal:
  """recurringRunTotal: the invoice total one run of the schedule creates."""
  customer = schedule["customer"]
  if not customer:
    return Decimal(0)
  treatment = (customer["customer_type"], customer["vat_number_validated"] is True, customer["country"])
  adoptable = get_article_vat_rate_adoption_set(*treatment)
  total = 0.0
  for item in schedule["items"]:
    if is_text_line(item):
      continue
    # invoice-line-amounts.ts at the pin rounds an undiscounted net too; rounding here is the same once line_amounts.py does.
    net = round_ore_double(compute_line_net(item["quantity"], item["unit_price"]))
    stored = None if item["vat_rate"] is None else to_double(item["vat_rate"])
    rate = 0 if not vat_registered else stored if stored in adoptable else get_vat_rules(*treatment).rate
    total = round_ore_double(total + net + net_vat(net, rate / 100))
  return from_double(total)


def recurring_flows(schedules: Iterable[Mapping[str, Any]], vat_registered: bool, window: ForecastWindow) -> tuple[list[CashFlow], list[ForecastCaveat]]:
  flows: list[CashFlow] = []
  foreign = 0
  for schedule in schedules:
    if not is_ledger_currency(schedule["currency"]):
      foreign += 1
      continue
    total = recurring_run_total(schedule, vat_registered)
    if total <= 0:
      continue
    for run in project_run_dates(schedule["next_run_date"], schedule["day_of_month"], max(1, schedule["interval_months"]), _RUNS_AHEAD):
      # A run whose day passed is sent by the next cron tick: it is due from today.
      due = invoice_due_date(max(run, window["today"]), schedule["payment_terms_days"])
      if due > window["end"]:
        break
      if is_past_due(due, window["today"]):
        continue
      flows.append(
        CashFlow(
          date=due,
          direction="in",
          amount=total,
          kind="derived",
          source="recurring_invoice",
          estimate=False,
          counterparty=schedule["customer"]["name"],
          reference=schedule["name"],
          ref={"type": "recurring_invoice_schedule", "id": schedule["id"]},
          confidence=None,
        )
      )
  caveats: list[ForecastCaveat] = []
  if foreign > 0:
    caveats.append(
      {
        "code": "FOREIGN_CURRENCY_SCHEDULES_LEFT_OUT",
        "message_sv": f"{foreign} återkommande faktura i annan valuta än SEK ingår inte i prognosen.",
        "message_en": f"{foreign} recurring invoice schedule(s) in a currency other than SEK are not in the forecast.",
      }
    )
  return flows, caveats


async def load_recurring_schedules(session: AsyncSession, company_id: UUID | str) -> tuple[list[dict[str, Any]], bool]:
  """loadRecurringSchedules: the active schedules, and whether the company is VAT-registered. As the cron reads it: only an explicit
  false is "not registered"."""
  repository = ForecastRepository(session, company_id)
  return await repository.active_recurring_schedules(), await repository.vat_registered() is not False
