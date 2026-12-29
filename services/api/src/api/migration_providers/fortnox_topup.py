"""The nightly top-up from Fortnox, for the companies that turned it on. Stub of
src/extensions/general/arcim-migration/lib/fortnox-topup.ts for its cron (PLAN 4.10)."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def run_fortnox_topups(session: AsyncSession, *, deadline: int, hard_deadline: int) -> dict[str, Any]:
  """runFortnoxTopups: every company whose top-up is on and due, the longest waiting first, starting none after `deadline`
  and cutting the one in flight at `hard_deadline` (epoch ms). Answers the FortnoxTopupSweepResult counts."""
  raise PortStub("src/extensions/general/arcim-migration/lib/fortnox-topup.ts:runFortnoxTopups")
