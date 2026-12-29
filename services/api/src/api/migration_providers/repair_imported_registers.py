"""Brings the customer and supplier cards older imports wrote up to what the import writes today (crm#1436). Stub of
src/extensions/general/arcim-migration/lib/repair-imported-registers.ts for its cron (PLAN 4.10)."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def run_register_repair(session: AsyncSession, deadline: int) -> dict[str, Any]:
  """runRegisterRepair: works through every company and provider with a live connection and no outcome yet, each from its
  stored cursor, reading until `deadline` (epoch ms). Answers `{pending, worked, finished, changed, errors}`."""
  raise PortStub("src/extensions/general/arcim-migration/lib/repair-imported-registers.ts:runRegisterRepair")
