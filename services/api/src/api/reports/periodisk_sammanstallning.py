"""The periodisk sammanställning (src/lib/reports/periodisk-sammanstallning.ts). Stubs (PLAN 4.10): the port comes with
reports.api.06, the route of reports.api.01 needs them."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def generate_periodisk_sammanstallning(session: AsyncSession, company_id: UUID | str, period_type: str, year: int, period: int) -> dict[str, Any]:
  """generatePeriodiskSammanstallning: the EU sales per buyer of a month ('monthly') or quarter ('quarterly')."""
  raise PortStub("src/lib/reports/periodisk-sammanstallning.ts:generatePeriodiskSammanstallning")


async def reconcile_ps_against_vat_declaration(session: AsyncSession, company_id: UUID | str, report: dict[str, Any]) -> dict[str, Any]:
  """reconcilePsAgainstVatDeclaration: the report with its totals compared with the momsdeklaration's rutor for the same dates."""
  raise PortStub("src/lib/reports/periodisk-sammanstallning.ts:reconcilePsAgainstVatDeclaration")
