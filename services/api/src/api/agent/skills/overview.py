"""src/lib/agent-skills/agent-bundle.ts: the Agenter page's overview. A stub (PLAN 4.10) until agent.api.02."""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

type AiClient = Literal["claude", "chatgpt", "grok"]


async def load_agents_overview(session: AsyncSession, company_id: UUID, client: AiClient = "claude") -> dict[str, Any]:
  """loadAgentsOverview: every curated agent with its knowledge, the company's own atoms and connection states. No bodies."""
  raise PortStub("src/lib/agent-skills/agent-bundle.ts:loadAgentsOverview")
