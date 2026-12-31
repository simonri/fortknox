"""Port of src/app/api/legal/accept/__tests__/route.test.ts (7), over the real app and database."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.common.route_context import request_user
from api.models.user import User
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.workspace.conftest import set_role
from api.workspace.legal_documents import ACCEPTED_VERSIONS
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DOCUMENTS = [{"key": key, "version": version} for key, version in ACCEPTED_VERSIONS.items()]


async def post(client: httpx.AsyncClient, **body: Any) -> httpx.Response:
  return await client.post("/legal/accept", json={"documents": DOCUMENTS, "method": "accept_documents", "analytics_consent": False, **body})


async def recorded(session: AsyncSession, user_id: UUID) -> list[tuple[Any, ...]]:
  rows = await session.execute(
    text("SELECT company_id, document_key, version, method FROM legal_acceptances WHERE user_id = :u ORDER BY document_key DESC"), {"u": user_id}
  )
  return [tuple(row) for row in rows]


async def analytics(session: AsyncSession, user_id: UUID) -> bool | None:
  return (await session.execute(text("SELECT analytics_consent FROM user_preferences WHERE user_id = :u"), {"u": user_id})).scalar_one_or_none()


async def contribution(session: AsyncSession, company_id: UUID) -> tuple[Any, ...] | None:
  row = (
    await session.execute(
      text("SELECT enabled, decided_by, decided_actor_type FROM company_capability_config WHERE company_id = :c AND capability_key = 'data:contribution'"),
      {"c": company_id},
    )
  ).one_or_none()
  return tuple(row) if row is not None else None


class TestAccept:
  async def test_401_when_unauthenticated(self, app: FastAPI, client: httpx.AsyncClient) -> None:
    app.dependency_overrides[request_user] = lambda: None
    assert (await post(client)).status_code == 401

  async def test_400_on_an_invalid_body_and_on_accept_all_with_a_choice_switched_off(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    company = str(uuid4())
    for body in (
      {"documents": []},
      {"method": "clicked", "analytics_consent": True},
      {"method": "signup"},
      {"extra": 1},
      {"company_id": "abc"},
      {"documents": [{"key": "cookies", "version": "2026-10-21"}, *DOCUMENTS]},
      {"content_contribution": False},
    ):
      assert (await post(client, **body)).status_code == 400, body
    for body in ({"analytics_consent": False}, {"analytics_consent": True, "company_id": company, "content_contribution": False}):
      response = await post(client, method="accept_all", **body)
      assert (response.status_code, response.json()["error"]["message"]) == (400, "Godkänn allt slår på alla val.")
    assert await recorded(session, user.id) == []

  async def test_409_when_a_document_version_is_stale_or_missing(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    for documents in ([DOCUMENTS[0], {"key": "dpa", "version": "2020-01-01"}], DOCUMENTS[:1]):
      response = await post(client, documents=documents)
      error = response.json()["error"]
      assert (response.status_code, error["code"], error["details"]) == (409, "CONFLICT", {"stale": ["dpa"]})
      assert error["message"] == "Villkoren har uppdaterats. Ladda om sidan och läs den nya versionen."
    assert await recorded(session, user.id) == []

  async def test_404_for_a_company_the_person_is_not_a_member_of(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    foreign = await seed_company(session)
    assert (await post(client, company_id=str(foreign.company_id))).status_code == 404
    assert await recorded(session, user.id) == []

  async def test_403_when_a_member_who_is_not_an_owner_or_admin_turns_content_contribution_on(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
  ) -> None:
    await set_role(session, tenant, "member")
    response = await post(client, company_id=str(tenant.company_id), content_contribution=True)
    assert response.status_code == 403
    assert response.json()["error"]["message"] == "Bara ägare och administratörer kan ändra företagets datadelning."
    assert await recorded(session, tenant.user_id) == []
    # Leaving it off is theirs to send, and decides nothing for the company.
    response = await post(client, company_id=str(tenant.company_id), content_contribution=False)
    assert (response.status_code, response.json()["data"]["content_contribution"]) == (200, None)

  async def test_records_the_documents_and_the_analytics_choice_without_a_company(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    response = await post(client)
    assert response.status_code == 200
    assert response.json()["data"] == {"accepted": ["terms", "dpa"], "analytics_consent": False, "content_contribution": None}
    assert await recorded(session, user.id) == [(None, d["key"], d["version"], "accept_documents") for d in DOCUMENTS]
    assert await analytics(session, user.id) is False

  async def test_accept_all_by_an_owner_documents_analytics_and_the_companys_content_contribution(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
  ) -> None:
    response = await post(client, method="accept_all", analytics_consent=True, company_id=str(tenant.company_id), content_contribution=True)
    assert response.status_code == 200
    assert response.json()["data"] == {"accepted": ["terms", "dpa"], "analytics_consent": True, "content_contribution": True}
    assert await recorded(session, tenant.user_id) == [(tenant.company_id, d["key"], d["version"], "accept_all") for d in DOCUMENTS]
    assert await analytics(session, tenant.user_id) is True
    assert await contribution(session, tenant.company_id) == (True, tenant.user_id, "user")
