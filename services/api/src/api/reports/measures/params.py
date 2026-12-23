"""src/lib/measures/params.ts (reports.api.11): fiscalPeriodContaining, ported ahead for the unexplained checks; the rest
is reports'."""

from datetime import date
from typing import TypedDict, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class MeasureFiscalPeriod(TypedDict):
  id: str
  name: str
  period_start: str
  period_end: str


async def fiscal_period_containing(session: AsyncSession, company_id: UUID | str, on: str) -> MeasureFiscalPeriod | None:
  """fiscalPeriodContaining: the fiscal period that contains `on`, or None. Raises on a failed read. Overlapping periods
  are prevented by an exclusion constraint; LIMIT 1 is defensive."""
  row = (
    (
      await session.execute(
        text("""
        SELECT id::text AS id, name, period_start::text AS period_start, period_end::text AS period_end FROM fiscal_periods
        WHERE company_id = CAST(:c AS uuid) AND period_start <= :on AND period_end >= :on
        ORDER BY period_start DESC LIMIT 1
      """),
        {"c": str(company_id), "on": date.fromisoformat(on)},
      )
    )
    .mappings()
    .first()
  )
  return cast(MeasureFiscalPeriod, dict(row)) if row else None
