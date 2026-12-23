"""Who may reach the Bolaget registers (port of src/lib/bolaget/gate.ts bolagetGate, ported ahead by bookkeeping.api.13
for the årsredovisning's "Hämta från styrelsen"; corporate adds bolagetHubAccess and closes the file): a company in the
BOLAGET_COMPANY_IDS rollout whose legal form keeps an aktiebok (an aktiebolag). One check for every door.

Two scopes. 'registers' (aktiebok, styrelse och firmateckning, verkliga huvudmän) also opens for a company in
BOLAGET_REGISTERS_COMPANY_IDS, and for one whose `bolaget_registers_enabled` is set: one set up from a company formation.
'all' (the default: meetings, capital, dividends, owner tax) stays on the rollout alone.
"""

from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.switches.bolaget_switch import is_bolaget_enabled, is_bolaget_registers_enabled
from api.companies.entity_type import keeps_share_register, resolve_company_entity_type

type BolagetGateCode = Literal["BOLAGET_DISABLED", "BOLAGET_NOT_FOR_LEGAL_FORM"]
type BolagetScope = Literal["registers", "all"]


async def _registers_opened_for(session: AsyncSession, company_id: UUID) -> bool:
  """Whether the registers were opened for this one company (a formation's setup)."""
  row = await session.execute(text("SELECT bolaget_registers_enabled FROM companies WHERE id = :c"), {"c": company_id})
  return row.scalar_one_or_none() is True


async def bolaget_gate(session: AsyncSession, company_id: UUID, scope: BolagetScope = "all") -> BolagetGateCode | None:
  """None when the company may use the registers, else the code that says why not."""
  if scope == "registers":
    is_open = is_bolaget_registers_enabled(str(company_id)) or await _registers_opened_for(session, company_id)
  else:
    is_open = is_bolaget_enabled(str(company_id))
  if not is_open:
    return "BOLAGET_DISABLED"
  return None if keeps_share_register(await resolve_company_entity_type(session, company_id)) else "BOLAGET_NOT_FOR_LEGAL_FORM"
