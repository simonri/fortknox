"""Port of src/app/api/user/analytics-consent/__tests__/route.test.ts, over the real app and database.

The TS mocked requireAuth and queued Supabase answers. Here the GET reads a real user_preferences row; the PUT's
write is workspace's storeAnalyticsConsent (a PortStub until workspace.api.02), replaced by a recorder that
performs the TS's upsert, or raises as a failed write did.
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.auth.identity import InMemoryIdentityProvider
from api.common.route_context import request_user
from api.models.user import User
from api.workspace import legal
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def anon(app: FastAPI) -> AsyncIterator[None]:
  previous = app.dependency_overrides[request_user]
  app.dependency_overrides[request_user] = lambda: None
  yield
  app.dependency_overrides[request_user] = previous


@pytest.fixture(autouse=True)
def _provider(idp: InMemoryIdentityProvider, hosted: pytest.MonkeyPatch) -> None:
  """A factor-less user: require_auth lets the AAL1 session through."""


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> list[tuple[UUID, bool]]:
  calls: list[tuple[UUID, bool]] = []

  async def store(session: AsyncSession, user_id: UUID, granted: bool) -> None:
    calls.append((user_id, granted))
    upsert = (
      "INSERT INTO user_preferences (user_id, analytics_consent, analytics_consent_at) VALUES (:u, :g, now()) "
      + "ON CONFLICT (user_id) DO UPDATE SET analytics_consent = EXCLUDED.analytics_consent, analytics_consent_at = EXCLUDED.analytics_consent_at"
    )
    await session.execute(text(upsert), {"u": user_id, "g": granted})

  monkeypatch.setattr(legal, "store_analytics_consent", store)
  return calls


class TestGetAnalyticsConsent:
  async def test_401_when_unauthenticated(self, client: httpx.AsyncClient, anon: None) -> None:
    assert (await client.get("/user/analytics-consent")).status_code == 401

  async def test_answers_null_for_a_person_never_asked(self, client: httpx.AsyncClient) -> None:
    res = await client.get("/user/analytics-consent")
    assert res.status_code == 200
    assert res.json()["data"] == {"granted": None, "decided_at": None}

  async def test_answers_the_stored_choice(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await session.execute(
      text("INSERT INTO user_preferences (user_id, analytics_consent, analytics_consent_at) VALUES (:u, true, :at)"),
      {"u": user.id, "at": datetime(2026, 10, 21, 10, 0, tzinfo=UTC)},
    )
    res = await client.get("/user/analytics-consent")
    data = res.json()["data"]
    assert data["granted"] is True
    assert datetime.fromisoformat(data["decided_at"]) == datetime(2026, 10, 21, 10, 0, tzinfo=UTC)


async def put(client: httpx.AsyncClient, body: Any) -> httpx.Response:
  return await client.put("/user/analytics-consent", json=body)


class TestPutAnalyticsConsent:
  async def test_401_when_unauthenticated(self, client: httpx.AsyncClient, anon: None, stored: list[Any]) -> None:
    assert (await put(client, {"granted": True})).status_code == 401
    assert stored == []

  async def test_400_on_an_invalid_body(self, client: httpx.AsyncClient, stored: list[Any]) -> None:
    assert (await put(client, {"granted": "yes"})).status_code == 400
    assert (await put(client, {"granted": True, "extra": 1})).status_code == 400
    assert stored == []

  async def test_stores_a_withdrawal(self, client: httpx.AsyncClient, session: AsyncSession, user: User, stored: list[Any]) -> None:
    res = await put(client, {"granted": False})
    assert res.status_code == 200
    assert res.json()["data"] == {"granted": False}
    assert stored == [(user.id, False)]
    row = (await session.execute(text("SELECT analytics_consent, analytics_consent_at FROM user_preferences WHERE user_id = :u"), {"u": user.id})).one()
    assert row.analytics_consent is False
    assert row.analytics_consent_at is not None

  async def test_500_envelope_when_the_write_fails(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(session: AsyncSession, user_id: UUID, granted: bool) -> None:
      raise RuntimeError("Failed to store analytics consent: down")

    monkeypatch.setattr(legal, "store_analytics_consent", fail)
    res = await put(client, {"granted": True})
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INTERNAL_ERROR"
