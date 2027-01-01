"""What the assistant's read of a transaction is made from: its underlag (src/lib/agent/categorize/underlag.ts) and the
deterministic candidate accounts (candidates.ts). Stubs (PLAN 4.10) until agent.api.04."""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def gather_underlag(session: AsyncSession, company_id: str, transaction_id: str, document_id: str | None = None) -> str:
  """gatherUnderlag: the receipt or invoice text matched to a transaction, as compact text; '' without one. Best-effort."""
  raise PortStub("src/lib/agent/categorize/underlag.ts:gatherUnderlag")


async def gather_candidates(session: AsyncSession, company_id: str, transaction: Mapping[str, Any], limit: int = 8) -> list[dict[str, Any]]:
  """gatherCandidates: the proposals the transactions page shows, reduced to accounts, highest confidence first. No model
  call."""
  raise PortStub("src/lib/agent/categorize/candidates.ts:gatherCandidates")
