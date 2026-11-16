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


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
  clear_brand_cache()
  yield
  clear_brand_cache()


async def test_answers_the_hosts_public_brand_to_an_anonymous_visitor(app: FastAPI, session: AsyncSession, user: User) -> None:
  await insert_brand_row(session, user)
  response = await anonymous(app, "GET", "/brand", params={"host": "app.siffra.se"})
  assert response.status_code == 200
  assert response.json() == {"brand": SIFFRA}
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
  assert response.json() == {"brand": None}


async def test_falls_back_to_the_forwarded_host_then_the_host_header(app: FastAPI, session: AsyncSession, user: User) -> None:
  await insert_brand_row(session, user)
  forwarded = await anonymous(app, "GET", "/brand", headers={"x-forwarded-host": "app.siffra.se"})
  assert forwarded.json() == {"brand": SIFFRA}
  host_header = await anonymous(app, "GET", "/brand", headers={"host": "app.siffra.se"})
  assert host_header.json() == {"brand": SIFFRA}
  assert (await anonymous(app, "GET", "/brand")).json() == {"brand": None}


async def test_brand_dev_domain_brands_localhost_only(client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
  await insert_brand_row(session, user)
  monkeypatch.setattr(settings, "BRAND_DEV_DOMAIN", "app.siffra.se")
  assert (await client.get("/brand", params={"host": "localhost:3001"})).json() == {"brand": SIFFRA}
  assert (await client.get("/brand", params={"host": "127.0.0.1"})).json() == {"brand": SIFFRA}
  assert (await client.get("/brand", params={"host": "app.fortknox.se"})).json() == {"brand": None}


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
  assert response.json() == {"brand": None}
