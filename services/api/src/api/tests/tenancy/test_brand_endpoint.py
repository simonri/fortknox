"""GET /brand (api.companies.brand_endpoints): the root layout's brand resolution (src/app/layout.tsx with
resolveRequestBrand and toPublicBrand), which Accounted did not test. The cases pin what the layout handed the
BrandProvider: the host's client-safe brand, null on unknown hosts and on a failed lookup, the BRAND_DEV_DOMAIN
override on localhost only, for anonymous visitors too.
"""

from collections.abc import Iterator

import httpx
import pytest
from api.companies import brand_endpoints
from api.companies.branding import clear_brand_cache
from api.models.user import User
from api.settings import settings
from api.tests.tenancy.test_branding import insert_brand_row
from api.tests.tenancy.test_byra_routes import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SIFFRA = {
  "appName": "Siffra",
  "logoUrl": None,
  "supportEmail": "support@siffra.se",
  "authEmailFrom": None,
  "brandColor": "#2563eb",
  "fontKey": "default",
  "domain": "app.siffra.se",
}

# The default font pair and no favicon: the head keeps the platform's pair and falls back to the logo, then the mark.
SIFFRA_HOST = {"brand": SIFFRA, "faviconUrl": None, "fontPair": None}
NO_BRAND = {"brand": None, "faviconUrl": None, "fontPair": None}


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
  clear_brand_cache()
  yield
  clear_brand_cache()


async def test_answers_the_hosts_public_brand_to_an_anonymous_visitor(app: FastAPI, session: AsyncSession, user: User) -> None:
  await insert_brand_row(session, user)
  response = await anonymous(app, "GET", "/brand", params={"host": "app.siffra.se"})
  assert response.status_code == 200
  assert response.json() == SIFFRA_HOST
  assert response.headers["cache-control"] == "private, no-store"


async def test_leaves_out_the_ops_internal_sender_fields(client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
  await insert_brand_row(session, user)
  await session.execute(
    text("UPDATE brands SET sender_domain = 'mail.siffra.se', auth_email_from = 'Siffra <no-reply@siffra.se>' WHERE domain = 'app.siffra.se'")
  )
  brand = (await client.get("/brand", params={"host": "APP.SIFFRA.SE:443"})).json()["brand"]
  assert brand == {**SIFFRA, "authEmailFrom": "Siffra <no-reply@siffra.se>"}


async def test_answers_null_for_an_unknown_host(client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
  await insert_brand_row(session, user)
  response = await client.get("/brand", params={"host": "app.fortknox.se"})
  assert response.status_code == 200
  assert response.json() == NO_BRAND


async def test_falls_back_to_the_forwarded_host_then_the_host_header(app: FastAPI, session: AsyncSession, user: User) -> None:
  await insert_brand_row(session, user)
  forwarded = await anonymous(app, "GET", "/brand", headers={"x-forwarded-host": "app.siffra.se"})
  assert forwarded.json() == SIFFRA_HOST
  host_header = await anonymous(app, "GET", "/brand", headers={"host": "app.siffra.se"})
  assert host_header.json() == SIFFRA_HOST
  assert (await anonymous(app, "GET", "/brand")).json() == NO_BRAND


async def test_brand_dev_domain_brands_localhost_only(client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
  await insert_brand_row(session, user)
  monkeypatch.setattr(settings, "BRAND_DEV_DOMAIN", "app.siffra.se")
  assert (await client.get("/brand", params={"host": "localhost:3001"})).json() == SIFFRA_HOST
  assert (await client.get("/brand", params={"host": "127.0.0.1"})).json() == SIFFRA_HOST
  assert (await client.get("/brand", params={"host": "app.fortknox.se"})).json() == NO_BRAND


async def test_a_failed_lookup_is_no_brand(client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
  class Broken:
    async def execute(self, *_args: object, **_kwargs: object) -> object:
      raise RuntimeError("boom")

  real = brand_endpoints.resolve_request_brand

  async def through_a_broken_session(host: str | None, **_kwargs: object) -> object:
    return await real(host, session=Broken())  # type: ignore[arg-type]

  monkeypatch.setattr(brand_endpoints, "resolve_request_brand", through_a_broken_session)
  response = await client.get("/brand", params={"host": "app.siffra.se"})
  assert response.status_code == 200
  assert response.json() == NO_BRAND


async def test_carries_the_favicon_the_layout_put_in_rel_icon(client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
  # layout.tsx: <link rel="icon" href={brand?.faviconUrl ?? brand?.logoUrl ?? branding.logoPath} />. PublicBrand has
  # no favicon, so the response carries it beside the brand.
  await insert_brand_row(session, user)
  await session.execute(
    text("UPDATE brands SET favicon_url = 'https://cdn.siffra.se/icon.png', logo_url = 'https://cdn.siffra.se/logo.png' WHERE domain = 'app.siffra.se'")
  )
  body = (await client.get("/brand", params={"host": "app.siffra.se"})).json()
  assert body["faviconUrl"] == "https://cdn.siffra.se/icon.png"
  assert body["brand"]["logoUrl"] == "https://cdn.siffra.se/logo.png"
  assert "faviconUrl" not in body["brand"]


@pytest.mark.parametrize(
  ("font_key", "pair"),
  [
    ("lora", {"display": "var(--font-lora), Georgia, serif", "body": "var(--font-source-sans), system-ui, sans-serif"}),
    ("fraunces", {"display": "var(--font-fraunces), Georgia, serif", "body": "var(--font-work-sans), system-ui, sans-serif"}),
    ("playfair", {"display": "var(--font-playfair), Georgia, serif", "body": "var(--font-public-sans), system-ui, sans-serif"}),
    # The default pair and an unknown key are no override: the layout set no <html> style.
    ("default", None),
    ("comic-sans", None),
  ],
)
async def test_carries_the_font_pair_of_the_brands_font_key(
  client: httpx.AsyncClient, session: AsyncSession, user: User, font_key: str, pair: dict[str, str] | None
) -> None:
  await insert_brand_row(session, user)
  await session.execute(text("UPDATE brands SET font_key = :k WHERE domain = 'app.siffra.se'"), {"k": font_key})
  body = (await client.get("/brand", params={"host": "app.siffra.se"})).json()
  assert body["fontPair"] == pair
  assert body["brand"]["fontKey"] == font_key
