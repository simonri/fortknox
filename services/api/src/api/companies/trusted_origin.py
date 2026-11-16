"""Which application origin an auth link (invite, password reset, email change) may point at (port of
src/lib/domains/trusted-app-origin.ts, ported early by tenancy.api.01).

The brands table is the only registry of white-label hosts. The request Host header is an input, never a trust
anchor: a host is used only when it is exactly the canonical app host or exactly a registered brand domain; anything
else falls back to the canonical origin (Accounted's NEXT_PUBLIC_APP_URL, Fortknox's FORTKNOX_FRONTEND_BASE_URL).
Accounted's Vercel deployment-own hostnames (VERCEL_URL) have no Fortknox counterpart and are dropped.
"""

from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.companies.branding import resolve_brand_result_by_host
from api.settings import settings

log = create_logger("trusted-app-origin")

LOCAL_APP_ORIGIN = "http://localhost:3000"

_LOCAL_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "[::1]", "::1"})


def _is_local_hostname(hostname: str) -> bool:
  return hostname in _LOCAL_HOSTNAMES or hostname.endswith(".localhost")


class BrandLookupFailedError(Exception):
  """The brands table could not be read, so the request host cannot be classified: refuse (503, retryable) rather
  than send a wrong-brand link."""

  code = "TRANSIENT_ERROR"
  status = 503

  def __init__(self, host: str) -> None:
    super().__init__(f"brand lookup failed for host {host}")
    self.host = host


@dataclass(frozen=True, slots=True)
class _Origin:
  scheme: str
  hostname: str
  port: str

  @property
  def origin(self) -> str:
    return f"{self.scheme}://{self.hostname}{f':{self.port}' if self.port else ''}"


_DEFAULT_PORTS = {"http": "80", "https": "443"}


def _normalize_hostname(hostname: str) -> str:
  return hostname.lower().removesuffix(".")


def _parse_http_origin(value: str | None) -> tuple[_Origin, str] | None:
  """An http(s) URL without credentials: its origin and the rest (path, query, fragment)."""
  if not value:
    return None
  try:
    parts = urlsplit(value.strip())
    hostname = parts.hostname
    port = parts.port
  except ValueError:
    return None
  if parts.scheme not in ("http", "https") or not hostname:
    return None
  if parts.username is not None or parts.password is not None:
    return None
  port_text = "" if port is None or str(port) == _DEFAULT_PORTS[parts.scheme] else str(port)
  if ":" in hostname:
    hostname = f"[{hostname}]"
  rest = (parts.path if parts.path not in ("", "/") else "") + (f"?{parts.query}" if parts.query else "") + (f"#{parts.fragment}" if parts.fragment else "")
  return _Origin(parts.scheme, hostname, port_text), rest


def _parse_host(value: str | None) -> _Origin | None:
  if not value or not value.strip():
    return None
  trimmed = value.strip()
  parsed = _parse_http_origin(trimmed if "://" in trimmed else f"https://{trimmed}")
  if parsed is None or parsed[1]:
    return None
  origin = parsed[0]
  return _Origin(origin.scheme, _normalize_hostname(origin.hostname), origin.port)


def get_canonical_app_origin() -> str:
  """The configured canonical application origin; paths, queries and fragments are discarded."""
  parsed = _parse_http_origin(settings.FRONTEND_BASE_URL)
  return parsed[0].origin if parsed is not None else LOCAL_APP_ORIGIN


async def resolve_trusted_app_origin(
  candidate: str | None, *, on_lookup_failure: Literal["throw", "canonical"] = "throw", session: AsyncSession | None = None
) -> str:
  """A request host (or browser origin) resolved to an application origin. Registered hosts are always upgraded to
  HTTPS; wildcards, suffixes and non-default ports are never accepted."""
  canonical_origin = get_canonical_app_origin()
  canonical = _parse_host(canonical_origin)
  assert canonical is not None
  parsed = _parse_host(candidate)
  if parsed is None:
    return canonical_origin

  if parsed.hostname == canonical.hostname and parsed.port == canonical.port:
    return canonical_origin

  # Local development: a local canonical trusts every local host and port on the same scheme.
  if _is_local_hostname(canonical.hostname) and _is_local_hostname(parsed.hostname):
    scheme = urlsplit(canonical_origin).scheme
    return f"{scheme}://{parsed.hostname}{f':{parsed.port}' if parsed.port else ''}"

  if parsed.hostname == canonical.hostname:
    return canonical_origin

  # A non-default port is not a hosted domain, even when its hostname matches.
  if parsed.port != "":
    return canonical_origin

  lookup = await resolve_brand_result_by_host(parsed.hostname, session=session)
  if lookup.lookup_failed:
    if on_lookup_failure == "canonical":
      log.warn("brand lookup failed; redirect falls back to the canonical origin", {"host": parsed.hostname})
      return canonical_origin
    log.warn("brand lookup failed; refusing to build an auth link for this host", {"host": parsed.hostname})
    raise BrandLookupFailedError(parsed.hostname)
  if lookup.brand is None:
    return canonical_origin
  return f"https://{_normalize_hostname(lookup.brand.domain)}"


def request_host(request: Request) -> str | None:
  """The host the request was addressed to at the public edge: the forwarded host, else the Host header."""
  forwarded = request.headers.get("x-forwarded-host")
  if forwarded is None:
    forwarded = request.headers.get("host")
  if forwarded:
    return forwarded
  parsed = _parse_http_origin(str(request.url))
  return parsed[0].origin.split("://", 1)[1] if parsed is not None else None


async def resolve_request_app_origin(
  request: Request, *, on_lookup_failure: Literal["throw", "canonical"] = "throw", session: AsyncSession | None = None
) -> str:
  """An API request resolved to a trusted application origin."""
  return await resolve_trusted_app_origin(request_host(request), on_lookup_failure=on_lookup_failure, session=session)


async def build_password_reset_redirect_to(host: str | None, *, session: AsyncSession | None = None) -> str:
  """A password-recovery callback on a registered application host; unknown hosts get the canonical one."""
  return f"{await resolve_trusted_app_origin(host, session=session)}/auth/callback?next=/reset-password"
