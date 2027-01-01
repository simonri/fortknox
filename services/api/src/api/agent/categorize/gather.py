"""What the assistant's read of a transaction is made from: its underlag (src/lib/agent/categorize/underlag.ts) and the
deterministic candidate accounts (candidates.ts, api.agent.categorize.candidates). The underlag is a stub (PLAN 4.10) until
agent.api.04 part 2."""

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.categorize.candidates import gather_candidates as gather_candidates
from api.common.port_stub import PortStub


async def gather_underlag(session: AsyncSession, company_id: str, transaction_id: str, document_id: str | None = None) -> str:
  """gatherUnderlag: the receipt or invoice text matched to a transaction, as compact text; '' without one. Best-effort."""
  raise PortStub("src/lib/agent/categorize/underlag.ts:gatherUnderlag")
