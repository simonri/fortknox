"""What the agent knows of a company, as GET /api/agent/knowledge shows it (src/lib/agent-context/{ledger-context,ledger-deep,
agent-competence}.ts). Stubs (PLAN 4.10) until agent.api.02; the RPC halves are in api.agent.ledger_context."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def build_ledger_context(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """buildLedgerContext: the ledger context the agent reads before booking, derived from live bookings."""
  raise PortStub("src/lib/agent-context/ledger-context.ts:buildLedgerContext")


async def build_deep_entities(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """buildDeepEntities: the full-history, entity-resolved counterparties and suppliers."""
  raise PortStub("src/lib/agent-context/ledger-deep.ts:buildDeepEntities")


async def build_agent_competence(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """buildAgentCompetence: the atoms and the facts the agent works with."""
  raise PortStub("src/lib/agent-context/agent-competence.ts:buildAgentCompetence")
