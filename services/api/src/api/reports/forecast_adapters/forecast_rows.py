"""Forecast rows (cash_forecast_rows): money someone expects that the books do not hold yet (port of
src/lib/forecast/adapters/forecast-rows.ts).

An open row counts on its date while that date is today or later; a row dated before today leaves the projection (it either
happened, and its bank row will realise it, or it did not). A row linked to an invoice or supplier invoice yields to it: the invoice
counts, as a receivable or payable, or is already paid and in the balance."""

from collections.abc import Iterable, Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.money import round_ore
from api.reports.forecast_adapters.repository import ForecastRepository
from api.reports.forecast_types import CashFlow, ForecastCaveat, ForecastWindow


def forecast_row_flows(rows: Iterable[Mapping[str, Any]], window: ForecastWindow, past_open_rows: int = 0) -> tuple[list[CashFlow], list[ForecastCaveat]]:
  """forecastRowFlows: the flows and caveats. `past_open_rows`: open rows dated before today, reported and never projected."""
  flows: list[CashFlow] = []
  past = past_open_rows
  for row in rows:
    if row["invoice_id"] or row["supplier_invoice_id"]:
      continue
    if row["expected_date"] < window["today"]:
      past += 1
      continue
    amount = round_ore(row["amount"])
    if row["expected_date"] > window["end"] or not amount > 0:
      continue
    flows.append(
      CashFlow(
        date=row["expected_date"],
        direction=row["direction"],
        amount=amount,
        kind="forecast",
        source="forecast_row",
        estimate=False,
        counterparty=row["external_source"],
        reference=row["category"] if row["note"] is None else row["note"],
        ref={"type": "cash_forecast_row", "id": row["id"]},
        confidence=row["confidence"],
      )
    )
  caveats: list[ForecastCaveat] = []
  if past > 0:
    caveats.append(
      {
        "code": "FORECAST_ROWS_PAST",
        "message_sv": f"{past} öppen prognosrad har ett datum före idag och ingår inte. Stryk den, eller ändra datumet om pengarna fortfarande väntas.",
        "message_en": f"{past} open forecast row(s) are dated before today and are left out. Cancel them, or move the date if the money is still expected.",
      }
    )
  return flows, caveats


async def load_open_forecast_rows(session: AsyncSession, company_id: UUID | str, window: ForecastWindow) -> tuple[list[dict[str, Any]], int]:
  """loadOpenForecastRows: the open rows inside the window, and how many open rows lie before it."""
  repository = ForecastRepository(session, company_id)
  return await repository.open_forecast_rows(window), await repository.past_open_forecast_rows(window["today"])
