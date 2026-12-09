"""Accounted's src/lib/auth/__tests__/require-write.test.ts against api.auth.service, over real Postgres.

The TS mocked the membership select and the RPC; here memberships are real company_members rows and
is_company_admin asks the kept SQL predicate public.user_is_company_admin for the session's user. The active company
(tenancy's get_active_company_id, a stub until tenancy lands) is a recorder, as the TS mocked getActiveCompanyId.
"""

import json
from uuid import UUID, uuid4

import pytest
from api.auth.service import company_admin_required_response, get_company_role, is_company_admin, require_write_permission
from api.common.db import DBContext, set_session_context
from api.companies import service as companies_service
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


class Active:
  def __init__(self) -> None:
    self.company_id: UUID | None = None
    self.calls = 0


@pytest.fixture
def active(monkeypatch: pytest.MonkeyPatch) -> Active:
  state = Active()

  async def get_active_company_id(session: AsyncSession, user_id: UUID) -> UUID | None:
    state.calls += 1
    return state.company_id

  monkeypatch.setattr(companies_service, "get_active_company_id", get_active_company_id)
  return state


async def member(session: AsyncSession, role: str | None) -> tuple[UUID, UUID]:
  owner = await insert_user(session)
  company_id = await insert_company(session, owner)
  user_id = owner if role == "owner" else await insert_user(session)
  if role == "owner":
    await insert_company_member(session, company_id, owner, "owner")
  elif role is not None:
    await insert_company_member(session, company_id, user_id, role)
  return user_id, company_id


def body(response: object) -> dict[str, object]:
  return json.loads(bytes(response.body))  # type: ignore[attr-defined]


class TestRequireWritePermission:
  @pytest.mark.parametrize("role", ["owner", "admin", "member"])
  async def test_returns_ok_for_non_viewers(self, session: AsyncSession, active: Active, role: str) -> None:
    user_id, active.company_id = await member(session, role)
    assert (await require_write_permission(session, user_id)).ok is True

  async def test_returns_403_for_viewer(self, session: AsyncSession, active: Active) -> None:
    user_id, active.company_id = await member(session, "viewer")
    result = await require_write_permission(session, user_id)
    assert result.ok is False and result.response is not None
    assert result.response.status_code == 403
    error = body(result.response)["error"]
    assert (error["code"], error["details"]) == ("FORBIDDEN", {"code": "ROLE_READ_ONLY"})  # type: ignore[index]
    assert "läsbehörighet" in error["message"]  # type: ignore[index]

  async def test_returns_403_when_user_has_no_membership(self, session: AsyncSession, active: Active) -> None:
    user_id, active.company_id = await member(session, None)
    result = await require_write_permission(session, user_id)
    assert result.ok is False and result.response is not None and result.response.status_code == 403

  async def test_returns_403_when_there_is_no_active_company(self, session: AsyncSession, active: Active) -> None:
    result = await require_write_permission(session, uuid4())
    assert result.ok is False and result.response is not None
    assert result.response.status_code == 403
    assert "aktivt företag" in body(result.response)["error"]  # type: ignore[operator]


class TestRequireWritePermissionWithAKnownRouteContext:
  async def test_skips_the_active_company_resolution_when_company_id_is_known(self, session: AsyncSession, active: Active) -> None:
    user_id, company_id = await member(session, "member")
    assert (await require_write_permission(session, user_id, company_id=company_id)).ok is True
    assert active.calls == 0

  async def test_skips_the_membership_select_when_the_role_is_known_too(self, session: AsyncSession, active: Active) -> None:
    # No membership row exists: only the known role can let this through.
    result = await require_write_permission(session, uuid4(), company_id=uuid4(), role="admin")
    assert result.ok is True
    assert active.calls == 0

  async def test_still_rejects_a_known_viewer_role_with_403(self, session: AsyncSession, active: Active) -> None:
    result = await require_write_permission(session, uuid4(), company_id=uuid4(), role="viewer")
    assert result.ok is False and result.response is not None and result.response.status_code == 403

  async def test_a_known_company_with_no_membership_row_is_rejected(self, session: AsyncSession, active: Active) -> None:
    user_id, company_id = await member(session, None)
    result = await require_write_permission(session, user_id, company_id=company_id)
    assert result.ok is False and result.response is not None and result.response.status_code == 403

  async def test_falls_back_to_resolution_when_no_context_is_passed(self, session: AsyncSession, active: Active) -> None:
    user_id, active.company_id = await member(session, "owner")
    assert (await require_write_permission(session, user_id)).ok is True
    assert active.calls == 1


class TestGetCompanyRole:
  async def test_returns_role_and_company_id_for_owner(self, session: AsyncSession, active: Active) -> None:
    user_id, active.company_id = await member(session, "owner")
    result = await get_company_role(session, user_id)
    assert result.ok is True
    assert (result.role, result.company_id) == ("owner", active.company_id)

  async def test_returns_role_for_viewer_does_not_block(self, session: AsyncSession, active: Active) -> None:
    user_id, active.company_id = await member(session, "viewer")
    result = await get_company_role(session, user_id)
    assert result.ok is True
    assert (result.role, result.company_id) == ("viewer", active.company_id)

  async def test_returns_403_when_user_has_no_membership(self, session: AsyncSession, active: Active) -> None:
    user_id, active.company_id = await member(session, None)
    result = await get_company_role(session, user_id)
    assert result.ok is False and result.response is not None and result.response.status_code == 403

  async def test_returns_403_when_there_is_no_active_company(self, session: AsyncSession, active: Active) -> None:
    result = await get_company_role(session, uuid4())
    assert result.ok is False and result.response is not None
    assert result.response.status_code == 403
    assert "aktivt företag" in body(result.response)["error"]  # type: ignore[operator]

  async def test_uses_a_known_company_and_role_without_any_query(self, session: AsyncSession, active: Active) -> None:
    company_id = uuid4()
    result = await get_company_role(session, uuid4(), company_id=company_id, role="viewer")
    assert (result.ok, result.role, result.company_id) == (True, "viewer", company_id)
    assert active.calls == 0

  async def test_reads_the_role_itself_when_the_known_role_is_none(self, session: AsyncSession, active: Active) -> None:
    # Not known is not "none": the membership select runs.
    user_id, company_id = await member(session, "member")
    result = await get_company_role(session, user_id, company_id=company_id, role=None)
    assert (result.ok, result.role, result.company_id) == (True, "member", company_id)


class TestIsCompanyAdmin:
  async def test_asks_the_database_predicate_for_the_given_company(self, session: AsyncSession) -> None:
    user_id, company_id = await member(session, "admin")
    await set_session_context(session, DBContext(user_id=user_id))
    assert await is_company_admin(session, company_id) is True

  @pytest.mark.parametrize("role", ["member", "viewer", None])
  async def test_answers_false_when_the_predicate_says_no(self, session: AsyncSession, role: str | None) -> None:
    user_id, company_id = await member(session, role)
    await set_session_context(session, DBContext(user_id=user_id))
    assert await is_company_admin(session, company_id) is False

  async def test_fails_closed_on_a_null_answer(self, session: AsyncSession) -> None:
    # No acting user: the predicate cannot match anyone.
    _, company_id = await member(session, "owner")
    assert await is_company_admin(session, company_id) is False

  async def test_raises_when_the_predicate_cannot_be_evaluated(self, session: AsyncSession) -> None:
    with pytest.raises(DBAPIError):
      await is_company_admin(session, "not-a-uuid")  # type: ignore[arg-type]


class TestCompanyAdminRequiredResponse:
  async def test_is_the_canonical_403_envelope_in_swedish_naming_the_roles(self) -> None:
    import structlog

    with capture_logs() as logs:
      response = company_admin_required_response(structlog.get_logger("test"), "req_test")
    assert response.status_code == 403
    assert response.headers["X-Request-Id"] == "req_test"
    error = body(response)["error"]
    assert isinstance(error, dict)
    assert error["code"] == "FORBIDDEN"
    assert error["message"] == "Bara företagets ägare eller en administratör kan göra det här."
    assert error["message_en"] == "Only the company owner or an administrator can do this."
    assert error["details"] == {"required_roles": ["owner", "admin"]}
    assert not [entry for entry in logs if entry["log_level"] == "error"]
