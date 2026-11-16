"""The brand of the host the web app is served on (tenancy.web.01): the server half of Accounted's root layout
(src/app/layout.tsx), which resolved the request's brand (resolveRequestBrand, src/lib/branding/request-brand.ts) and
handed its client-safe subset (toPublicBrand) to the BrandProvider.

  GET /brand    the host's PublicBrand, or null on a default or unknown host, with what the layout put in the
                document head from the brand row: its favicon_url (the rel=icon order favicon, logo, default mark)
                and its font pair (getBrandFontPair(brand.fontKey), the <html> --font-display/--font-body style)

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
from api.companies.branding_config import get_brand_font_pair, to_public_brand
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


class BrandFontPairOut(BaseModel):
  """fonts.ts BrandFontPair: the values of the --font-display and --font-body CSS variables."""

  display: str
  body: str


class HostBrandOut(BaseModel):
  """The brand beside what the root layout read from the full brand row for the document head, which PublicBrand
  leaves out: the favicon (brand.faviconUrl) and the font pair (null for the default pair, an unknown key or no brand)."""

  model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

  brand: PublicBrandOut | None
  favicon_url: str | None = None
  font_pair: BrandFontPairOut | None = None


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
  pair = get_brand_font_pair(brand.font_key)
  return HostBrandOut(
    brand=PublicBrandOut(**asdict(to_public_brand(brand))),
    favicon_url=brand.favicon_url,
    font_pair=BrandFontPairOut(display=pair.display, body=pair.body) if pair is not None else None,
  )
