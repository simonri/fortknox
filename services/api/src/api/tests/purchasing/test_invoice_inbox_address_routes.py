"""GET /inbox/address and POST /inbox/rotate of the invoice inbox over the ported rotate_company_inbox RPC. The caller's
role is the test user's real membership row."""

from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.settings import settings
from api.tests.fixtures.pg import as_user
from api.tests.purchasing.conftest import set_role
from api.tests.purchasing.inbox_harness import body_of, make_ctx, make_request, route
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def call(session: AsyncSession, company: UUID, user: User, method: str, path: str) -> Any:
  ctx, _, _ = make_ctx(session, company, user.id)
  return await route(method, path)(make_request(method, path), ctx)


class TestInboxAddress:
  async def test_answers_503_without_an_inbound_domain(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "")
    assert (await call(session, company, user, "GET", "/inbox/address")).status_code == 503
    assert (await call(session, company, user, "POST", "/inbox/rotate")).status_code == 503

  async def test_returns_the_active_address_and_rotates_it_for_an_owner(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "inbox.fortknox.example")
    before = body_of(await call(session, company, user, "GET", "/inbox/address"))["data"]
    assert before["address"] == f"{before['local_part']}@inbox.fortknox.example"
    assert before["status"] == "active"

    async with as_user(session, user.id, company):
      rotated = await call(session, company, user, "POST", "/inbox/rotate")
    assert rotated.status_code == 200
    after = body_of(rotated)["data"]
    assert after["local_part"] != before["local_part"]
    assert after["address"] == f"{after['local_part']}@inbox.fortknox.example"
    statuses = dict((await session.execute(text("SELECT local_part, status FROM company_inboxes WHERE company_id = :c"), {"c": company})).all())
    assert statuses == {before["local_part"]: "deprecated", after["local_part"]: "active"}

  async def test_refuses_the_rotation_for_a_member(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "inbox.fortknox.example")
    await set_role(session, company, user.id, "member")
    response = await call(session, company, user, "POST", "/inbox/rotate")
    assert (response.status_code, body_of(response)) == (403, {"error": "Behörighet saknas."})
