"""The measures' registry (src/lib/measures/registry.ts, reports.api.11): the seam the forecast's opening balance reads."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.common.port_stub import PortStub


async def get_measure(
  session: AsyncSession, company_id: UUID | str, measure_id: str, params: Mapping[str, Any], *, today: str | None = None
) -> OperationOutcome:
  """getMeasure: one measure's value: `data` is the MeasureValue (measure_id, value, as_of, ...), or a coded refusal."""
  raise PortStub("src/lib/measures/registry.ts:getMeasure")
