"""The liquidity forecast's projection (src/lib/forecast/build.ts, reports.api.11): the seam the Likviditetsprognos route calls."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

MAX_FORECAST_WEEKS = 26


async def build_cash_forecast(session: AsyncSession, company_id: UUID | str, *, weeks: int | None = None, today: str | None = None) -> dict[str, Any]:
  """buildCashForecast: the company's bank balance from `today` (Stockholm's by default) over `weeks` ISO weeks (13 by default):
  the CashForecast of src/lib/forecast/types.ts, whose `today` the route reads."""
  raise PortStub("src/lib/forecast/build.ts:buildCashForecast")
