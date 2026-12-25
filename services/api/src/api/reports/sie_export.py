"""The SIE 4 export (src/lib/reports/sie-export.ts). Stubs (PLAN 4.10): the port comes with reports.api.07, the SIE export route of
reports.api.01 needs them."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def generate_sie_export(session: AsyncSession, company_id: UUID | str, options: Mapping[str, Any]) -> str:
  """generateSIEExport: a räkenskapsår as SIE 4 text. `options` is {fiscal_period_id, company_name, org_number,
  exclude_year_end_closing}."""
  raise PortStub("src/lib/reports/sie-export.ts:generateSIEExport")


def encode_sie_to_cp437(content: str) -> bytes:
  """encodeSIEToCP437: the text in the code page the SIE standard names (#FORMAT PC8)."""
  raise PortStub("src/lib/reports/sie-export.ts:encodeSIEToCP437")
