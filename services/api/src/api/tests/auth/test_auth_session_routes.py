"""Ports of src/app/api/auth/me/__tests__/route.test.ts and the status and unenrol cases of
src/app/api/auth/mfa/__tests__/route.test.ts, over the real app and database.

GoTrue's getUser and its factor list are the identity provider's record (InMemoryIdentityProvider); the verified
claims' `aal` is the token's (UserInfo.aal). The enrol and verify cases have no counterpart: TOTP enrolment and
verification are Universal Login's MFA under Auth0 (DECISIONS 2026-12-06), so those routes are not the API's.
"""

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from api.auth.identity import Factor, InMemoryIdentityProvider
from api.auth.schemas import UserInfo
from api.common.route_context import request_user
from api.models.user import User
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SUB = "auth0|test-user"
FACTOR_ID = "totp|dev_5c0a2f5e7d2b"


@pytest_asyncio.fixture
async def as_user(app: FastAPI) -> AsyncIterator[Any]:
  previous = app.dependency_overrides[request_user]

  def use(info: UserInfo | None) -> None:
    app.dependency_overrides[request_user] = lambda: info

  yield use
  app.dependency_overrides[request_user] = previous


@pytest.fixture(autouse=True)
def account(idp: InMemoryIdentityProvider, hosted: Any, as_user: Any, user: User) -> InMemoryIdentityProvider:
  idp.add_user(
    SUB,
    "kund@example.com",
    app_metadata={"has_password": True, "provider": "email", "bankid_pending": True, "internal_flag": "x"},
    factors=[
      Factor(id=FACTOR_ID, factor_type="totp", status="verified", friendly_name="accounted"),
      Factor(id="stale-1", factor_type="totp", status="unverified", friendly_name="accounted"),
    ],
  )
  as_user(UserInfo(sub=SUB, email="test@example.com", aal="aal1"))
  return idp


class TestGetAuthMe:
  async def test_401s_without_a_session(self, client: httpx.AsyncClient, as_user: Any) -> None:
    as_user(None)
    res = await client.get("/auth/me")
    assert res.status_code == 401
    assert res.json() == {"error": {"code": "unauthorized", "message": "Du är inte inloggad.", "message_en": "You are not signed in."}}

  async def test_returns_the_user_with_only_the_app_metadata_flags_the_auth_pages_read(self, client: httpx.AsyncClient, user: User) -> None:
    res = await client.get("/auth/me")
    assert res.status_code == 200
    assert res.json()["data"] == {
      "id": str(user.id),
      "email": user.email,
      "new_email": None,
      "is_anonymous": False,
      "app_metadata": {"has_password": True},
      "aal": {"currentLevel": "aal1", "nextLevel": "aal2"},
    }
    assert "no-store" in res.headers["cache-control"]

  async def test_answers_aal1_aal1_without_a_verified_factor_and_null_when_the_claims_carry_no_level(
    self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider, as_user: Any
  ) -> None:
    idp.users[SUB].factors = [Factor(id="f1", factor_type="totp", status="unverified")]
    as_user(UserInfo(sub=SUB, email="test@example.com", aal=None))
    res = await client.get("/auth/me")
    assert res.json()["data"]["aal"] == {"currentLevel": None, "nextLevel": "aal1"}

  async def test_names_a_pending_address_change(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await session.execute(text("UPDATE users SET email_change = 'ny@example.com' WHERE id = :u"), {"u": user.id})
    res = await client.get("/auth/me")
    assert res.json()["data"]["new_email"] == "ny@example.com"

  async def test_answers_the_tokens_app_metadata_when_the_provider_cannot_be_asked(
    self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider, as_user: Any
  ) -> None:
    idp.fail["get_user"] = RuntimeError("provider down")
    as_user(UserInfo(sub=SUB, email="test@example.com", aal="aal2", app_metadata={"bankid_linked": True, "providers": ["x"]}))
    res = await client.get("/auth/me")
    assert res.status_code == 200
    assert res.json()["data"]["app_metadata"] == {"bankid_linked": True}


class TestGetAuthMfa:
  async def test_401s_without_a_session(self, client: httpx.AsyncClient, as_user: Any) -> None:
    as_user(None)
    assert (await client.get("/auth/mfa")).status_code == 401

  async def test_lists_the_server_side_factors_and_both_assurance_levels(self, client: httpx.AsyncClient) -> None:
    res = await client.get("/auth/mfa")
    assert res.status_code == 200
    body = res.json()["data"]
    assert body["factors"] == [
      {"id": FACTOR_ID, "factor_type": "totp", "status": "verified", "friendly_name": "accounted"},
      {"id": "stale-1", "factor_type": "totp", "status": "unverified", "friendly_name": "accounted"},
    ]
    assert body["currentLevel"] == "aal1"
    assert body["nextLevel"] == "aal2"


async def unenroll(client: httpx.AsyncClient, body: Any) -> httpx.Response:
  return await client.post("/auth/mfa/unenroll", json=body)


class TestPostAuthMfaUnenroll:
  async def test_401s_without_a_session(self, client: httpx.AsyncClient, as_user: Any, idp: InMemoryIdentityProvider) -> None:
    as_user(None)
    assert (await unenroll(client, {"factorId": FACTOR_ID})).status_code == 401
    assert idp.calls_to("delete_factor") == []

  async def test_400s_without_a_factor_id(self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider) -> None:
    assert (await unenroll(client, {})).status_code == 400
    assert (await unenroll(client, {"factorId": "not an id"})).status_code == 400
    assert idp.calls_to("delete_factor") == []

  async def test_refuses_a_verified_factor_below_aal2_so_the_settings_page_can_step_up(self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider) -> None:
    res = await unenroll(client, {"factorId": FACTOR_ID})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "insufficient_aal"
    assert idp.calls_to("delete_factor") == []
    assert [f.id for f in idp.users[SUB].factors] == [FACTOR_ID, "stale-1"]

  async def test_removes_the_factor(self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider, as_user: Any) -> None:
    as_user(UserInfo(sub=SUB, email="test@example.com", aal="aal2"))
    res = await unenroll(client, {"factorId": FACTOR_ID})
    assert res.status_code == 200
    assert res.json() == {"data": {"unenrolled": True}}
    assert idp.calls_to("delete_factor") == [(SUB, {"factor_id": FACTOR_ID})]
    assert [f.id for f in idp.users[SUB].factors] == ["stale-1"]

  async def test_removes_an_unverified_factor_at_aal1(self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider) -> None:
    res = await unenroll(client, {"factorId": "stale-1"})
    assert res.status_code == 200
    assert [f.id for f in idp.users[SUB].factors] == [FACTOR_ID]

  async def test_never_deletes_a_method_that_is_not_a_listed_mfa_factor(self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider) -> None:
    # Auth0 lists the password and email methods under authentication-methods too; they are no MFA factor, and the
    # route must not delete one at AAL1 because the AAL2 rule never saw it.
    async def delete_anything(sub: str, factor_id: str) -> None:
      idp.calls.append(("delete_factor", sub, {"factor_id": factor_id}))

    idp.delete_factor = delete_anything  # type: ignore[method-assign]
    res = await unenroll(client, {"factorId": "password|dev_abc"})
    assert res.status_code == 404
    assert idp.calls_to("delete_factor") == []

  async def test_passes_the_providers_refusal_through(self, client: httpx.AsyncClient) -> None:
    res = await unenroll(client, {"factorId": "totp|dev_unknown"})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "mfa_factor_not_found"
