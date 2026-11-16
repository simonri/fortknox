"""The host-aware PWA manifest (src/app/manifest.ts, web_shell.api.01). Accounted had no test for it; these pin its
output for the canonical host and a branded host, and that the route is public and outside the proxy's CSP: as in
Accounted, where next.config's headers() gave it the static policy, its CSP and security headers come from the edge's
static table (api.common.security.headers.header_rules)."""

import json
import re
from collections.abc import Iterator
from uuid import uuid4

import httpx
import pytest
from api.common.security.headers import CATCH_ALL_SOURCE, header_rules, static_content_security_policy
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


def edge_headers(path: str) -> dict[str, str]:
  """The headers the edge's static table puts on `path`: every matching rule, in order (Next's headers()). Each
  source is one path-to-regexp custom group, read anchored, case-insensitive, with an optional trailing slash."""
  out: dict[str, str] = {}
  for rule in header_rules():
    if re.match(f"^{rule['source']}/?$", path, re.IGNORECASE):
      out.update({h["key"]: h["value"] for h in rule["headers"]})
  return out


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
    # The API stamps no policy here, so the browser never sees two: the edge applies the static table, which gives the
    # path the static CSP plus the catch-all security headers, as Accounted's next.config headers() did.
    assert "content-security-policy" not in res.headers
    catch_all = next(rule for rule in header_rules() if rule["source"] == CATCH_ALL_SOURCE)
    assert edge_headers("/manifest.webmanifest") == {
      **{h["key"]: h["value"] for h in catch_all["headers"]},
      "Content-Security-Policy": static_content_security_policy(),
    }
    assert json.loads(res.text) == expected("Siffra", "#2563eb")

  async def test_forwarded_host_wins_over_host(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await insert_brand(session, user)
    res = await client.get("/manifest.webmanifest", headers={"x-forwarded-host": "app.siffra.se"})
    assert res.status_code == 200
    assert res.json()["name"] == "Siffra"
