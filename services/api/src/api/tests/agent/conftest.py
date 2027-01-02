"""Shared fixtures for the agent tests: the `client` fixture's user in a company of their own."""

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace
from types import FunctionType
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.agent.pending.commit import dispatch
from api.ai.config import get_ai_status
from api.common.route_context import request_user
from api.models.user import User
from api.onboarding import service as onboarding
from api.tests.agent.commit_world import CommitWorld
from api.tests.agent.rows import insert_row, pending_operation, scalars
from api.tests.agent.worklist_world import LogLines, Work
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_user, set_active_company
from api.tests.invoicing.conftest import install
from api.tests.invoicing.owner_fakes import is_sandbox_company
from api.tests.ledger.owner_fakes import fake_if_stubbed, guard_sandbox
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["insert_row", "pending_operation", "scalars"]


@pytest_asyncio.fixture
async def tenant(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> Seeded:
  """The `client` fixture's user, owner of their active company, with an open 2026 fiscal period."""
  fake_if_stubbed(monkeypatch, onboarding, "guard_sandbox", guard_sandbox)
  company_id = await insert_company(session, user.id)
  await insert_company_member(session, company_id, user.id, "owner")
  await set_active_company(session, user.id, company_id)
  return Seeded(user.id, company_id, await insert_fiscal_period(session, user.id, company_id))


@pytest.fixture
def work(session: AsyncSession, tenant: Seeded) -> Work:
  return Work(session, tenant.company_id, tenant.user_id, tenant.fiscal_period_id)


@pytest.fixture
def worklist_log(monkeypatch: pytest.MonkeyPatch) -> LogLines:
  return LogLines(monkeypatch)


@pytest_asyncio.fixture
async def anonymous(app: FastAPI, client: httpx.AsyncClient) -> AsyncIterator[httpx.AsyncClient]:
  """The client without a signed-in user."""
  override = app.dependency_overrides.pop(request_user)
  yield client
  app.dependency_overrides[request_user] = override


async def set_role(session: AsyncSession, tenant: Seeded, role: str) -> None:
  await session.execute(
    text("UPDATE company_members SET role = :r WHERE company_id = :c AND user_id = :u"), {"r": role, "c": tenant.company_id, "u": tenant.user_id}
  )


async def leave_company(session: AsyncSession, tenant: Seeded, company_id: UUID | None = None) -> None:
  await session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id or tenant.company_id, "u": tenant.user_id})


async def second_company(session: AsyncSession, tenant: Seeded, role: str | None = "owner") -> UUID:
  """Another company; the tenant's user is a member of it with `role`, or not at all (None)."""
  company_id = await insert_company(session, tenant.user_id, name="Andra AB")
  if role:
    await insert_company_member(session, company_id, tenant.user_id, role)
  return company_id


async def colleague(session: AsyncSession, tenant: Seeded) -> UUID:
  """Another member of the tenant's company."""
  user_id = await insert_user(session)
  await insert_company_member(session, tenant.company_id, user_id, "member")
  return user_id


async def conversation(session: AsyncSession, tenant: Seeded, **values: Any) -> str:
  return await insert_row(
    session, "agent_conversations", **{"company_id": tenant.company_id, "user_id": tenant.user_id, "intent_id": "general.help", "title": "T", **values}
  )


@dataclass
class Calls:
  """A stand-in for a function: records the arguments of each call, and answers `result` (calling it when it is a function) or
  raises it."""

  result: Any = None
  seen: list[tuple[tuple[Any, ...], dict[str, Any]]] = field(default_factory=list)

  def _answer(self, *args: Any, **kwargs: Any) -> Any:
    self.seen.append((args, kwargs))
    if isinstance(self.result, Exception):
      raise self.result
    return self.result(*args, **kwargs) if isinstance(self.result, FunctionType) else self.result

  async def __call__(self, *args: Any, **kwargs: Any) -> Any:
    answer = self._answer(*args, **kwargs)
    return await answer if hasattr(answer, "__await__") else answer

  def sync(self, *args: Any, **kwargs: Any) -> Any:
    return self._answer(*args, **kwargs)


@pytest.fixture
def ai_status() -> Callable[..., Callable[[], Any]]:
  """get_ai_status answering with the given fields."""
  return lambda **values: lambda: replace(get_ai_status(), **values)


@pytest_asyncio.fixture
async def world(session: AsyncSession, tenant: Seeded, user: User, monkeypatch: pytest.MonkeyPatch) -> CommitWorld:
  """The tenant's company with its settings, for approvals that run their executor."""
  install(monkeypatch)
  fake_if_stubbed(monkeypatch, dispatch, "is_sandbox_company", is_sandbox_company)
  world = CommitWorld(session, tenant, user)
  await world.settings(accounting_method="accrual", vat_registered=True)
  return world
