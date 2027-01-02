"""src/lib/agent-context/agent-work.ts: what one card of the agent picture did. A stub (PLAN 4.10) until agent.api.15 part 2, which ports the
file."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def load_agent_card_work(session: AsyncSession, company_id: UUID, user_id: UUID, card_id: str) -> dict[str, Any] | None:
  """loadAgentCardWork: the AgentCardWork of the card (`{card, questions, proposals}`, keys as in the TS), or None for a card the person cannot
  list."""
  raise PortStub("src/lib/agent-context/agent-work.ts:loadAgentCardWork")
