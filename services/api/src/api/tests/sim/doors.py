"""The company is built through the doors a customer's agent uses (tests/sim/doors.ts): the MCP tools, called as the
server calls them. A staged write is approved at once, as a person would approve it, so a refusal anywhere in the chain
stops the build with the tool's own sentence."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from api.common.db import DBContext, set_session_context
from api.companies.scoping import scope_session
from api.mcp import service as mcp_service
from api.worker import JobQueueManager
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

type Args = dict[str, Any]
# Tool answers are JSON whose shape the build reads field by field.
type Answer = dict[str, Any]


class SimRefusal(RuntimeError):
  """A door that did not do what the event asked."""


class SimDoors:
  def __init__(self, sessions: async_sessionmaker[AsyncSession], company_id: UUID, user_id: UUID) -> None:
    self._sessions = sessions
    self.company_id = company_id
    self.user_id = user_id

  @asynccontextmanager
  async def session(self) -> AsyncIterator[AsyncSession]:
    """One request's session: the company's scope, committed at the end. No worker runs beside the simulated company, so
    the jobs a request queues are dropped rather than left on somebody's Redis."""
    JobQueueManager.set()
    try:
      async with self._sessions() as session, session.begin():
        await set_session_context(session, DBContext(user_id=self.user_id, company_id=self.company_id, actor_type="api_key"))
        scope_session(session, self.company_id)
        yield session
    finally:
      JobQueueManager.close()

  async def call(self, name: str, args: Args | None = None) -> Answer:
    """A read, or a write that commits on the call."""
    async with self.session() as session:
      return await mcp_service.execute_gnubok_tool(
        session, name, {"__keyScopes": [], **(args or {})}, str(self.company_id), str(self.user_id), {"type": "api_key"}
      )

  async def write(self, name: str, args: Args | None = None) -> Answer:
    """A staged write, approved: answers what the commit answered."""
    staged = await self.call(name, args)
    operation_id = staged.get("operation_id")
    if not isinstance(operation_id, str):
      raise SimRefusal(f"{name} staged nothing: {json.dumps(staged, default=str)[:500]}")
    return await self.approve(name, operation_id)

  async def approve(self, name: str, operation_id: str) -> Answer:
    answer = await self.call("gnubok_approve_pending_operation", {"operation_id": operation_id, "confirmed": True})
    if answer.get("status") != "committed":
      raise SimRefusal(f"{name} was not committed: {json.dumps(answer, default=str)[:800]}")
    return answer.get("data") or {}
