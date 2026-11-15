"""Agent services. Stubs for the parts other modules need before agent is ported (PLAN 4.10)."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def check_and_increment_agent_quota(session: AsyncSession, user_id: UUID | str, minute_max: int, day_max: int) -> dict[str, Any]:
  """The `check_and_increment_agent_quota` RPC (db_objects: agent, python_service): atomic per-user minute and day
  quota in agent_rate_counters, answering `{ok}` or `{ok: false, scope, retry_after_sec}`."""
  raise PortStub("function:check_and_increment_agent_quota")
