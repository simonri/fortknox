"""Who may reach the Bolaget registers (port of src/lib/bolaget/gate.ts): a company in the
BOLAGET_COMPANY_IDS rollout whose legal form keeps an aktiebok (an aktiebolag). One check for every door.

Two scopes. 'registers' (aktiebok, styrelse och firmateckning, verkliga huvudmän) also opens for a company in
BOLAGET_REGISTERS_COMPANY_IDS, and for one whose `bolaget_registers_enabled` is set: one set up from a company formation.
'all' (the default: meetings, capital, dividends, owner tax) stays on the rollout alone.
"""

from typing import Literal, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.commitments_switch import commitments_enabled_for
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


class BolagetHubAccess(TypedDict):
  """Which halves of the Bolaget pages the company has (src/lib/bolaget/hub.ts)."""

  # The registers (aktiebok, styrelse): the rollout, or a company set up from a formation, and a form that keeps an aktiebok.
  registers: bool
  # Meetings, capital and owner tax: the rollout and a form that keeps an aktiebok.
  money: bool
  # Avtal och åtaganden: the rollout, any form.
  agreements: bool


async def bolaget_hub_access(session: AsyncSession, company_id: UUID) -> BolagetHubAccess:
  """The registers by the gate above, Avtal och åtaganden by the same rollout for every form."""
  return {
    "registers": await bolaget_gate(session, company_id, "registers") is None,
    "money": await bolaget_gate(session, company_id, "all") is None,
    "agreements": commitments_enabled_for(str(company_id)),
  }
