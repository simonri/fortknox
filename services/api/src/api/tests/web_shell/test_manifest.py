"""The host-aware PWA manifest (src/app/manifest.ts, web_shell.api.01). Accounted had no test for it; these pin its
output for the canonical host and a branded host, and that the route is public and outside the proxy's CSP."""

import json
from collections.abc import Iterator
from uuid import uuid4

import httpx
import pytest
from api.companies.branding import clear_brand_cache
from api.companies.branding_config import get_branding
from api.models.user import User
from api.tests.tenancy.conftest import new_team
from api.web_shell.service import build_manifest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SIZES = [72, 96, 128, 144, 152, 192, 384, 512]


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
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


def expected(name: str, theme_color: str) -> dict:
  b = get_branding()
  return {
    "name": name,
    "short_name": name,
    "description": b.app_description,
    "start_url": "/",
    "display": "standalone",
    "background_color": b.manifest_background_color,
    "theme_color": theme_color,
    "orientation": "portrait-primary",
    "icons": [{"src": f"{b.pwa_icon_base_path}/icon-{s}.png", "sizes": f"{s}x{s}", "type": "image/png", "purpose": "any maskable"} for s in SIZES],
    "categories": ["business", "finance", "productivity"],
    "lang": "sv-SE",
  }


@pytest.mark.asyncio
class TestBuildManifest:
  async def test_unknown_or_missing_host_gets_the_platform_branding(self, session: AsyncSession) -> None:
    b = get_branding()
    for host in (None, "app.fortknox.example", "unknown.example.com"):
      manifest = await build_manifest(host, session=session)
      assert manifest == expected(b.app_name, b.manifest_theme_color)
      assert list(manifest) == list(expected(b.app_name, b.manifest_theme_color))

  async def test_branded_host_gets_the_brand_name_and_color(self, session: AsyncSession, user: User) -> None:
    await insert_brand(session, user)
    manifest = await build_manifest("app.siffra.se", session=session)
    assert manifest == expected("Siffra", "#2563eb")
    # Only the name and theme color are the brand's; the description and background stay the platform's.
    assert manifest["description"] == get_branding().app_description


@pytest.mark.asyncio
class TestManifestRoute:
  async def test_serves_the_manifest_for_the_request_host_without_auth(self, app: FastAPI, session: AsyncSession, user: User) -> None:
    await insert_brand(session, user)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anonymous:
      res = await anonymous.get("/manifest.webmanifest", headers={"host": "app.siffra.se"})
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("application/manifest+json")
    assert "content-security-policy" not in res.headers
    assert json.loads(res.text) == expected("Siffra", "#2563eb")

  async def test_forwarded_host_wins_over_host(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await insert_brand(session, user)
    res = await client.get("/manifest.webmanifest", headers={"x-forwarded-host": "app.siffra.se"})
    assert res.status_code == 200
    assert res.json()["name"] == "Siffra"
