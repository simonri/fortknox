"""Attributes for every cookie the server writes; port of src/lib/supabase/cookie-options.ts.

CASA ADA AL1 2.3.1/2.3.2: no Set-Cookie without HttpOnly, none without Secure where TLS is in use. Deletions carry
the attributes too. Accounted's `supabaseAuthCookieOptions` has no counterpart: the Auth0 session is not a cookie
the API writes.
"""

from typing import Literal, NotRequired, TypedDict
from urllib.parse import urlsplit

from starlette.datastructures import Headers

from api.common.public_flags import is_self_hosted


class ServerCookieOptions(TypedDict):
  path: Literal["/"]
  same_site: Literal["lax"]
  http_only: Literal[True]
  secure: bool
  max_age: NotRequired[int]


def request_protocol_from_headers(headers: Headers | None) -> str | None:
  """The protocol a request arrived over as the public edge saw it: reverse proxies put it in x-forwarded-proto
  (first hop wins)."""
  forwarded = headers.get("x-forwarded-proto") if headers is not None else None
  if not forwarded:
    return None
  first = forwarded.split(",")[0].strip().lower()
  return first or None


def _is_https_protocol(protocol: str | None) -> bool:
  if not protocol:
    return False
  normalized = protocol.strip().lower()
  if normalized.endswith(":"):
    normalized = normalized[:-1]
  return normalized == "https"


def _is_https_url(value: str | None) -> bool:
  """Whether a configured app URL is served over TLS. A value that does not parse as an absolute URL (the Docker
  sentinel) reads as "not https"."""
  if not value:
    return False
  try:
    parts = urlsplit(value)
  except ValueError:
    return False
  return parts.scheme.lower() == "https" and bool(parts.netloc)


def should_use_secure_cookies(request_protocol: str | None = None) -> bool:
  """Whether server-set cookies get the Secure attribute.

  - Served over https (per request): always.
  - Self-hosted: only when the app URL (FORTKNOX_FRONTEND_BASE_URL, Accounted's NEXT_PUBLIC_APP_URL) is https. A
    plain-http LAN install must keep working: a browser drops a Secure cookie set over http.
  - Otherwise production: always (the hosted product is https-only); local http development: never.
  """
  from api.settings import Environment, settings

  if _is_https_protocol(request_protocol):
    return True
  if is_self_hosted():
    return _is_https_url(settings.FRONTEND_BASE_URL)
  return settings.ENV == Environment.production


def http_only_cookie_options(max_age: int | None = None, request_protocol: str | None = None) -> ServerCookieOptions:
  """Options for any server-set cookie that page scripts never read."""
  options: ServerCookieOptions = {
    "path": "/",
    "same_site": "lax",
    "http_only": True,
    "secure": should_use_secure_cookies(request_protocol),
  }
  if max_age is not None:
    options["max_age"] = max_age
  return options


def expired_cookie_options(request_protocol: str | None = None) -> ServerCookieOptions:
  """Options for deleting a server-set cookie (Max-Age 0, same attributes)."""
  return http_only_cookie_options(0, request_protocol)
