"""Port of src/app/api/auth/logout/__tests__/route.test.ts (ported early by auth.delta.01).

GoTrue's signOut({ scope }) is the identity provider's session revocation: 'local' revokes the request's Auth0 session,
'global' every session of the user (Auth0 GET /users/{id}/sessions, POST /sessions/{id}/revoke, which also revokes
the refresh tokens issued under each). Not ported (DECISIONS 2026-12-02): the session-cookie deletion after a refused
revocation (the Auth0 session is no cookie the API writes) and the cross-site refusal (a bearer-token request). The
session-bound helper cookies are the browser's to clear: apps/web lib/auth/session-client.test.ts.
"""

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from api.auth.identity import IdentityError, InMemoryIdentityProvider
from api.auth.schemas import UserInfo
from api.common.route_context import request_user
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

SUB = "auth0|logout-user"
THIS_SESSION = "this-browser"


@pytest_asyncio.fixture
async def as_user(app: FastAPI) -> AsyncIterator[Any]:
  previous = app.dependency_overrides[request_user]

  def use(info: UserInfo | None) -> None:
    app.dependency_overrides[request_user] = lambda: info

  yield use
  app.dependency_overrides[request_user] = previous


@pytest.fixture(autouse=True)
def sessions(idp: InMemoryIdentityProvider, hosted: Any, as_user: Any) -> InMemoryIdentityProvider:
  idp.sessions[SUB] = [THIS_SESSION, "laptop", "phone"]
  as_user(UserInfo(sub=SUB, email="user@example.com", session_id=THIS_SESSION))
  return idp


async def logout(client: httpx.AsyncClient, body: Any = None) -> httpx.Response:
  return await client.post("/auth/logout", json={} if body is None else body)


class TestLogout:
  async def test_ends_only_this_browsers_session_by_default(self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider) -> None:
    res = await logout(client)
    assert res.status_code == 200
    assert res.json()["data"]["revoked"] is True
    assert [sid for sid, _ in idp.calls_to("revoke_session")] == [THIS_SESSION]
    assert idp.sessions[SUB] == ["laptop", "phone"]
    assert "no-store" in res.headers["cache-control"]

  async def test_ends_this_session_with_an_explicit_scope_local_too(self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider) -> None:
    await logout(client, {"scope": "local"})
    assert [sid for sid, _ in idp.calls_to("revoke_session")] == [THIS_SESSION]

  async def test_ends_every_session_of_the_user_with_scope_global(self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider) -> None:
    res = await logout(client, {"scope": "global"})
    assert res.status_code == 200
    assert res.json()["data"]["revoked"] is True
    assert [sid for sid, _ in idp.calls_to("revoke_session")] == [THIS_SESSION, "laptop", "phone"]
    assert idp.sessions[SUB] == []

  async def test_says_so_when_the_auth_server_refuses_a_sign_out_everywhere(self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider) -> None:
    idp.fail["revoke_session"] = IdentityError("Too many requests", code="over_request_rate_limit", status=429)
    res = await logout(client, {"scope": "global"})
    assert res.status_code == 200
    assert res.json()["data"]["revoked"] is False

  async def test_400s_on_an_unknown_scope(self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider) -> None:
    res = await logout(client, {"scope": "others"})
    assert res.status_code == 400
    assert res.json()["error"] == {"code": "validation_error", "message": "Ogiltig utloggning.", "message_en": "Invalid sign-out request."}
    assert idp.calls_to("list_sessions") == []
    assert idp.calls_to("revoke_session") == []

  async def test_works_without_any_session(self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider, as_user: Any) -> None:
    as_user(None)
    res = await logout(client)
    assert res.status_code == 200
    assert res.json()["data"]["revoked"] is True
    assert "set-cookie" not in res.headers
    assert idp.calls_to("revoke_session") == []

  async def test_an_aal1_session_of_an_enrolled_user_passes_the_mfa_gate(self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider, as_user: Any) -> None:
    # A recovery sign-in lands on /reset-password before the step-up; its "Logga ut från alla enheter" must still
    # reach the route (api-mfa-gate.ts AAL1_SESSION_ROUTES).
    as_user(UserInfo(sub=SUB, email="user@example.com", session_id=THIS_SESSION, aal="aal1", has_verified_factor=True))
    res = await logout(client, {"scope": "global"})
    assert res.status_code == 200, res.text
    assert res.json()["data"]["revoked"] is True
    assert idp.sessions[SUB] == []

  async def test_says_so_when_the_auth_server_refuses_a_local_sign_out(self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider) -> None:
    idp.fail["revoke_session"] = IdentityError("upstream down", code="unexpected_failure", status=500)
    res = await logout(client)
    assert res.status_code == 200
    assert res.json()["data"]["revoked"] is False
