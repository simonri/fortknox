"""GET /extensions/catalog: the registry the /extensions pages read (integrations_core.web.01).

Accounted's three pages were server components that imported SECTORS and the WORKSPACES map and called
getRequestAppName(); there was no route and no test of their data. These cases pin the route that replaces those
imports: the enabled extensions (getAllExtensions; the pin dropped the sector shells), the workspace keys, the
request's app name, and the 401.
"""

from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import httpx
import pytest
from api.common.route_context import request_user
from api.companies.branding import clear_brand_cache
from api.companies.branding_config import get_branding
from api.integrations import catalog, sectors
from api.models.user import User
from api.tests.tenancy.conftest import new_team
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/extensions/catalog"


@pytest.fixture(autouse=True)
def _fresh_brand_cache() -> Iterator[None]:
  clear_brand_cache()
  yield
  clear_brand_cache()


async def insert_brand(session: AsyncSession, user: User, domain: str = "app.siffra.se") -> None:
  team_id = await new_team(session, user, kind="byra")
  await session.execute(
    text("""
      INSERT INTO brands (id, team_id, domain, app_name, brand_color, support_email, signup_mode)
      VALUES (:id, :t, :d, 'Siffra', '#2563eb', 'support@siffra.se', 'open')
    """),
    {"id": uuid4(), "t": team_id, "d": domain},
  )


class TestCatalogRoute:
  async def test_shipped_config_lists_the_enabled_extensions_and_their_workspaces(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog.settings, "INTEGRATIONS_ENABLED", None)

    response = await client.get(URL)

    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    body = response.json()
    assert list(body) == ["extensions", "workspaces", "appName"]
    assert body["extensions"] == sectors.get_all_extensions()
    assert [e["slug"] for e in body["extensions"]] == list(catalog.ACCOUNTED_ENABLED_IDS)
    assert {e["sector"] for e in body["extensions"]} == {"general"}
    # WORKSPACES as Accounted generated it for the shipped config (calendar, cloud-backup and enable-banking have no
    # workspace page at the pin, and tic lost its own with integrations_core.delta.04).
    assert body["workspaces"] == [
      "general/arcim-migration",
      "general/invoice-inbox",
    ]

  async def test_definition_keeps_the_generator_keys(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog.settings, "INTEGRATIONS_ENABLED", "calendar")

    body = (await client.get(URL)).json()

    [calendar] = body["extensions"]
    assert calendar == {
      "slug": "calendar",
      "name": "Kalender",
      "sector": "general",
      "category": "operations",
      "icon": "Calendar",
      "dataPattern": "core",
      "description": "Synka deadlines och fakturornas förfallodagar med Apple Calendar, Google Calendar eller Outlook",
      "longDescription": "Prenumerera på deadlines och fakturornas förfallodagar i Apple Calendar, Google Calendar eller Outlook. Länken skapar du under Inställningar, Ditt konto.",  # noqa: E501
      "readsCoreTables": ["invoices", "deadlines", "customers"],
    }
    # The calendar keeps its definition but has no workspace page at the pin.
    assert body["workspaces"] == []

  async def test_core_only_build_lists_no_extensions(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog.settings, "INTEGRATIONS_ENABLED", "")

    body = (await client.get(URL)).json()

    assert body["extensions"] == []
    assert body["workspaces"] == []

  async def test_app_name_is_the_platform_name_on_an_unknown_host(self, client: httpx.AsyncClient) -> None:
    body = (await client.get(URL, params={"host": "unknown.example"})).json()

    assert body["appName"] == get_branding().app_name

  async def test_app_name_is_the_brand_name_on_a_brand_host(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await insert_brand(session, user)

    by_param = (await client.get(URL, params={"host": "app.siffra.se"})).json()
    by_forwarded_host = (await client.get(URL, headers={"x-forwarded-host": "app.siffra.se"})).json()

    assert by_param["appName"] == "Siffra"
    assert by_forwarded_host["appName"] == "Siffra"

  async def test_anonymous_request_is_unauthorized(self, app: FastAPI) -> None:
    override: Any = app.dependency_overrides.pop(request_user)
    try:
      async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
        response = await anon.get(URL)
    finally:
      app.dependency_overrides[request_user] = override

    assert response.status_code == 401
    assert response.json() == {"error": "Unauthorized"}
