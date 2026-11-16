"""The brand of the host the web app is served on (tenancy.web.01): the server half of Accounted's root layout
(src/app/layout.tsx), which resolved the request's brand (resolveRequestBrand, src/lib/branding/request-brand.ts) and
handed its client-safe subset (toPublicBrand) to the BrandProvider.

  GET /brand    the host's PublicBrand, or null on a default or unknown host

Public: the layout resolved the brand for every visitor, signed in or not, before any page rendered (the login and
signup screens carry the byrå's name and logo). It reads nothing but the brands row of the host.
"""

from dataclasses import asdict
from typing import Annotated

from fastapi import Query, Request
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel
from starlette.responses import Response

from api.companies.branding import resolve_request_brand
from api.companies.branding_config import to_public_brand
from api.companies.router import router
from api.companies.trusted_origin import request_host
from api.postgres import DBSession


class PublicBrandOut(BaseModel):
  """public-brand.ts PublicBrand, in its camelCase spelling (apps/web/src/lib/branding/public-brand.ts)."""

  model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

  app_name: str
  logo_url: str | None
  support_email: str
  auth_email_from: str | None
  brand_color: str
  font_key: str
  domain: str


class HostBrandOut(BaseModel):
  brand: PublicBrandOut | None


@router.get("/brand", summary="The brand of the host the web app is served on", response_model=HostBrandOut)
async def host_brand(
  request: Request,
  response: Response,
  session: DBSession,
  host: Annotated[str | None, Query(description="The host the SPA is served on (window.location.host)")] = None,
) -> HostBrandOut:
  """The host is the one the SPA names (it calls the API cross-origin), else the request's forwarded host, then its
  Host header, as the layout read headers().get('host'). BRAND_DEV_DOMAIN brands localhost as resolveRequestBrand
  did. A failed lookup is no brand: the layout's resolveBrandByHost answered null and the page rendered the platform
  defaults."""
  brand = await resolve_request_brand(host if host is not None else request_host(request), session=session)
  # Per host and changed by the byrå's brand settings: never served from a shared cache.
  response.headers["Cache-Control"] = "private, no-store"
  if brand is None:
    return HostBrandOut(brand=None)
  return HostBrandOut(brand=PublicBrandOut(**asdict(to_public_brand(brand))))
