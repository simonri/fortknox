"""The daily collections ladder (src/lib/collections/autopilot.ts, invoicing.api.16).

Stub (PLAN 4.10), needed by the invoices.collections_ladder job (invoicing.api.15). Answers and rows are mappings with the TypeScript's keys.
"""

from typing import Any

from api.common.port_stub import PortStub

LADDER_RUN_BUDGET_MS = 240_000


async def run_ladder_cron(*, log: Any, deadline_ms: int) -> dict[str, Any]:
  """runLadderCron: stage each enabled company's batch of the day for review; answers {enabled, companies, staged, failed,
  ...}. Opens its own sessions, one per company."""
  raise PortStub("src/lib/collections/autopilot.ts:runLadderCron")
