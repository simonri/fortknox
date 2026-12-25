"""Shared fixtures for the tenancy route tests.

Accounted's route tests mocked requireAuth, getActiveCompanyId and the Supabase client. Here requests run through
the real routes against the migrated database: the `client` fixture authenticates as the test user, and the active
company is resolved for real from the rows a test inserts. Auth's write guards (requireWritePermission,
isCompanyAdmin) are still stubs (auth.api.02), so `write_guards` stands in for them with the predicates they port:
a viewer (or non-member) is refused writes, and the admin gate passes owners and admins.
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.auth import service as auth_service
from api.common.errors import error_response_from_code
from api.common.port_stub import PortStub
from api.logging import Logger
from api.models.user import User
from api.tests.fixtures.pg import insert_company, insert_company_member, set_active_company
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass
class Guards:
  write_calls: list[UUID | None] = field(default_factory=list)
  admin_calls: list[UUID] = field(default_factory=list)
  # None: answer from the database; a bool forces the answer.
  admin: bool | None = None


@pytest.fixture(autouse=True)
def write_guards(monkeypatch: pytest.MonkeyPatch) -> Guards:
  guards = Guards()

  async def require_write_permission(session: AsyncSession, user_id: UUID, *, company_id: UUID | None = None, role: str | None = None) -> Any:
    guards.write_calls.append(company_id)
    member_role = (
      await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user_id})
    ).scalar_one_or_none()
    if member_role is None or member_role == "viewer":
      return auth_service.WritePermissionResult(ok=False, response=JSONResponse({"error": "Du har endast läsbehörighet i detta företag."}, status_code=403))
    return auth_service.WritePermissionResult(ok=True)

  async def is_company_admin(session: AsyncSession, company_id: UUID) -> bool:
    guards.admin_calls.append(company_id)
    if guards.admin is not None:
      return guards.admin
    role = (
      await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = app.current_user_id()"), {"c": company_id})
    ).scalar_one_or_none()
    return role in ("owner", "admin")

  def company_admin_required_response(log: Logger, request_id: str) -> JSONResponse:
    return error_response_from_code("FORBIDDEN", log, request_id=request_id, details={"required_roles": ["owner", "admin"]})

  monkeypatch.setattr(auth_service, "require_write_permission", require_write_permission)
  monkeypatch.setattr(auth_service, "is_company_admin", is_company_admin)
  monkeypatch.setattr(auth_service, "company_admin_required_response", company_admin_required_response)
  return guards


async def make_company(
  session: AsyncSession,
  owner: User | UUID,
  *,
  name: str = "Acme AB",
  role: str = "owner",
  entity_type: str = "aktiebolag",
  active: bool = True,
  team_id: UUID | None = None,
) -> UUID:
  """A company with `owner` as a member in `role`, made the user's active company unless active=False."""
  user_id = owner.id if isinstance(owner, User) else owner
  company_id = await insert_company(session, user_id, name=name, entity_type=entity_type, team_id=team_id)
  await insert_company_member(session, company_id, user_id, role)
  if active:
    await set_active_company(session, user_id, company_id)
  return company_id


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  """The test user's active company, which they own."""
  return await make_company(session, user)


async def new_team(session: AsyncSession, member: User | UUID, *, kind: str = "personal", role: str = "owner", name: str = "Byrån") -> UUID:
  """A team (`kind` personal or byra) with `member` in `role`. The earliest byrå membership is the user's byrå, so each
  gets the clock's time: now() is the same for every team of the test's transaction."""
  user_id = member.id if isinstance(member, User) else member
  team_id = uuid4()
  await session.execute(text("INSERT INTO teams (id, name, created_by, kind) VALUES (:id, :n, :u, :k)"), {"id": team_id, "n": name, "u": user_id, "k": kind})
  await session.execute(
    text(
      "INSERT INTO team_members (team_id, user_id, role, created_at) VALUES (:t, :u, :r, clock_timestamp()) "
      + "ON CONFLICT (team_id, user_id) DO UPDATE SET role = EXCLUDED.role, created_at = EXCLUDED.created_at"
    ),
    {"t": team_id, "u": user_id, "r": role},
  )
  return team_id


def fake_while_stubbed(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, fake: Any, *probe: Any) -> None:
  """Replace `module.name` with `fake` only while it is still a PortStub (calling it with `probe` raises PortStub):
  once the owner module ports it, the test runs the real code with no edit."""
  try:
    getattr(module, name)(*probe)
  except PortStub:
    monkeypatch.setattr(module, name, fake)
