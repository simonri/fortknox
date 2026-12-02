"""Workspace module services (wave 6). Stubs until the module lands (docs/port/PLAN.md section 4.10)."""

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def is_ai_switched_off(session: AsyncSession, company_id: str, now: float | None = None) -> bool:
  """Whether the company switched AI off (company_capability_config, the data-choices AI key), cached per company."""
  raise PortStub("src/lib/legal/data-choices-store.ts:isAiSwitchedOff")
