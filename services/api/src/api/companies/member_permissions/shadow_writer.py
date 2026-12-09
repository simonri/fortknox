"""The permission shadow's only I/O (shadow.py): one insert per logged disagreement into permission_shadow_log, after
the response, in a session of its own (port of src/lib/permissions/shadow-writer.ts, which wrote through the service
role: the table had no policy for any other role).

The shadow tests replace insert_shadow_row (as Accounted's unit test setup replaced this module), so no door test
reaches a database through it.
"""

from contextlib import AbstractAsyncContextManager
from typing import Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db.postgres import AsyncSessionMaker, create_async_sessionmaker
from api.models.platform import PermissionShadowLog, PermissionShadowLogDecideOutcome, PermissionShadowLogPrincipalKind, PermissionShadowLogTodayOutcome
from api.postgres import create_async_engine

SHADOW_INSERT_ACTOR = "permissions.shadow_insert"
"""Writes one row after the response (the TS's after()); api.companies.jobs."""


class ShadowRow(TypedDict):
  """One row of permission_shadow_log: ids and codes only, never a request body or a name."""

  company_id: str
  user_id: str
  agent_identity_id: str | None
  api_key_id: str | None
  principal_kind: Literal["person", "agent", "assistant"]
  door: str
  method: str | None
  today_outcome: Literal["allow", "stage", "deny"]
  today_code: str | None
  decide_outcome: Literal["allow", "stage", "sign", "deny"]
  decide_reason: str
  permission: str
  expected: bool
  expected_reason: str | None


def _uuid(value: str | None) -> UUID | None:
  return UUID(value) if value is not None else None


async def write_shadow_row(session: AsyncSession, row: ShadowRow) -> None:
  session.add(
    PermissionShadowLog(
      company_id=UUID(row["company_id"]),
      user_id=UUID(row["user_id"]),
      agent_identity_id=_uuid(row["agent_identity_id"]),
      api_key_id=_uuid(row["api_key_id"]),
      principal_kind=PermissionShadowLogPrincipalKind(row["principal_kind"]),
      door=row["door"],
      method=row["method"],
      today_outcome=PermissionShadowLogTodayOutcome(row["today_outcome"]),
      today_code=row["today_code"],
      decide_outcome=PermissionShadowLogDecideOutcome(row["decide_outcome"]),
      decide_reason=row["decide_reason"],
      permission=row["permission"],
      expected=row["expected"],
      expected_reason=row["expected_reason"],
    )
  )
  await session.flush()


_own_sessionmaker: AsyncSessionMaker | None = None


def _open_session() -> AbstractAsyncContextManager[AsyncSession]:
  """A session of the write's own: the worker's when the Dramatiq middleware has booted it (the actor run), else one
  from an engine this module creates once (the API process, where the on_discard fallback and the no-manager branch of
  shadow._run_after_response write in process; the worker's middleware never boots there)."""
  from api.worker import SQLAlchemyMiddleware

  global _own_sessionmaker
  try:
    return SQLAlchemyMiddleware.get_async_session()
  except RuntimeError:
    pass
  if _own_sessionmaker is None:
    _own_sessionmaker = create_async_sessionmaker(create_async_engine("app"))
  return _own_sessionmaker()


async def insert_shadow_row(row: ShadowRow) -> None:
  try:
    async with _open_session() as session:
      await write_shadow_row(session, row)
      await session.commit()
  except Exception as error:
    raise RuntimeError(f"permission shadow insert failed: {error}") from error
