"""What the ported purchasing RPCs share: the RAISE EXCEPTION of a plpgsql body as a driver error, and the caller
the SQL read from the JWT.

A ported RPC raises `RpcRaise`, a `DBAPIError` whose `orig` carries the message and SQLSTATE the SQL raised, so the
callers that caught a PostgREST error (an `except DBAPIError` around the call, `sqlstate()`/`db_message()`,
`pg_error_code()`/`pg_error_message()`) read it exactly as they read a statement the database refused.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.actor_context import get_actor
from api.common.db import current_db_context
from api.common.link_basis import door_link_basis, resolve_link_basis


class _RaisedInSql(Exception):
  """The driver-side half of an RpcRaise: what asyncpg's PostgresError carries (sqlstate, message)."""

  def __init__(self, message: str, sqlstate: str) -> None:
    super().__init__(message)
    self.message = message
    self.sqlstate = sqlstate
    self.detail: str | None = None
    self.hint: str | None = None


class RpcRaise(DBAPIError):
  """`RAISE EXCEPTION '<message>' USING ERRCODE = '<sqlstate>'` of a ported RPC."""

  def __init__(self, message: str, sqlstate: str = "P0001") -> None:
    super().__init__(None, None, _RaisedInSql(message, sqlstate))
    self.message = message
    self.sqlstate = sqlstate

  def __str__(self) -> str:
    return self.message


def session_user_id(session: AsyncSession) -> UUID | None:
  """`auth.uid()`: the signed-in user of the request the session serves (None on a service path: a cron, a worker)."""
  ctx = current_db_context(session)
  return ctx.user_id if ctx is not None else None


async def session_link_basis(session: AsyncSession, door: str | None) -> str | None:
  """resolve_link_basis(<door>, p_actor_type): the commit actor, else the session's actor setting. A system session with
  no user only marks the service door, which carried no actor setting in Accounted (as match_batch_allocate reads it)."""
  actor = get_actor()
  ctx = current_db_context(session)
  if actor is None and ctx is not None and ctx.user_id is None and ctx.actor_type == "system":
    return door_link_basis(door, None)
  return await resolve_link_basis(session, door, actor.type if actor is not None else None)


async def caller_is_company_member(session: AsyncSession, company_id: Any) -> bool:
  """public.caller_is_company_member(p_company_id) for the session's user."""
  user_id = session_user_id(session)
  if user_id is None:
    return False
  found = (
    await session.execute(text("SELECT 1 FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = :u"), {"c": str(company_id), "u": user_id})
  ).scalar_one_or_none()
  return found is not None


async def guard_jwt_member(session: AsyncSession, company_id: Any) -> None:
  """The RPCs' tenant guard: `IF v_jwt_role IN ('anon','authenticated') AND NOT caller_is_company_member(...)`. A
  JWT caller is a request with a signed-in user; a service path (no user) passes."""
  if session_user_id(session) is not None and not await caller_is_company_member(session, company_id):
    raise RpcRaise(f"unauthorized: caller is not a member of company {company_id}", "42501")
