"""api.companies.company_access.read_live_membership (src/lib/company/company-access.ts), against real Postgres. Not a
port of a TS test file: Accounted covered readLiveMembership through its callers' tests (the MCP company routing's
company-access.test.ts is the mcp module's)."""

from typing import Any

import pytest
from api.companies.company_access import LiveMembership, read_live_membership
from api.models.user import User
from api.tests.fixtures.pg import insert_user
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestReadLiveMembership:
  async def test_answers_the_role_and_the_settings_name_before_the_company_name(self, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user, name="Acme AB", role="admin")
    assert await read_live_membership(session, user.id, company) == LiveMembership(role="admin", company_name="Acme AB")
    await session.execute(text("INSERT INTO company_settings (company_id, company_name) VALUES (:c, 'Acme Display AB')"), {"c": company})
    assert await read_live_membership(session, user.id, company) == LiveMembership(role="admin", company_name="Acme Display AB")

  async def test_falls_back_to_the_company_name_when_the_settings_name_is_blank_and_to_none_without_either(
    self, session: AsyncSession, user: User
  ) -> None:
    company = await make_company(session, user, name="Acme AB")
    await session.execute(text("INSERT INTO company_settings (company_id, company_name) VALUES (:c, '   ')"), {"c": company})
    assert await read_live_membership(session, user.id, company) == LiveMembership(role="owner", company_name="Acme AB")
    await session.execute(text("UPDATE companies SET name = '' WHERE id = :c"), {"c": company})
    assert await read_live_membership(session, user.id, company) == LiveMembership(role="owner", company_name=None)

  async def test_answers_none_for_a_non_member_and_for_an_archived_company_alike(self, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user)
    assert await read_live_membership(session, await insert_user(session), company) is None
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": company})
    assert await read_live_membership(session, user.id, company) is None

  async def test_raises_when_the_read_fails_could_not_check_is_not_no(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await make_company(session, user)
    failure = OperationalError("SELECT", {}, Exception("boom"))

    async def failing(*_: Any, **__: Any) -> Any:
      raise failure

    monkeypatch.setattr(session, "execute", failing)
    with pytest.raises(OperationalError) as raised:
      await read_live_membership(session, user.id, company)
    assert raised.value is failure
