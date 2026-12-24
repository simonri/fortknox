"""A collection case and its trail (src/lib/collections/case.ts, invoicing.api.17).

Stubs (PLAN 4.10), needed by the invoice collection routes (invoicing.api.15). Answers and rows are mappings with the TypeScript's keys.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def load_case_events(session: AsyncSession, case_id: Any, limit: int = 200) -> list[dict[str, Any]]:
  """loadCaseEvents: the case's events, oldest first."""
  raise PortStub("src/lib/collections/case.ts:loadCaseEvents")


def case_view(row: Any, events: list[dict[str, Any]]) -> dict[str, Any]:
  """caseView: the case as the invoice page reads it (CollectionCaseView: id, isOpen, stage, openedAt, actions, ...)."""
  raise PortStub("src/lib/collections/case.ts:caseView")
