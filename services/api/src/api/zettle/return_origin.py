"""Where a Zettle callback may send the browser (port of src/extensions/general/zettle/lib/return-origin.ts)."""

from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.whatwg_url import url_origin
from api.companies import branding


async def validate_return_origin(stored: str | None, app_origin: str, *, session: AsyncSession | None = None) -> str:
  """Re-validate the origin stored on a pending connection before redirecting to it. The connect route stores a validated
  value, but the column is not an authorization boundary: an edited row must never turn the OAuth callback into an open
  redirect. Accepted: the canonical app origin, or an https origin whose host resolves to a brand in the brands table.
  Anything else falls back to the app origin."""
  if not stored:
    return app_origin
  origin = url_origin(stored)
  if origin is None or origin == url_origin(app_origin):
    return app_origin
  parts = urlsplit(origin)
  if parts.scheme != "https" or parts.port:
    return app_origin
  hostname = parts.hostname or ""
  brand = await branding.resolve_brand_by_host(hostname, session=session)
  if brand is None or brand.domain.lower() != hostname.lower():
    return app_origin
  return f"https://{hostname}"
