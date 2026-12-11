"""Doubles for tenancy's brand resolution, trusted app origins, landing and team-invite acceptance (PortStubs in
api.companies.service until tenancy lands), for the auth tests that used them.

The TS tests mocked these modules (resolveBrandByHost/resolveBrandResultByHost, trusted-app-origin,
resolveLandingDestination, acceptPendingTeamInviteByToken) or ran the real trusted-app-origin over a mocked brand
lookup. The origin doubles here are a line-for-line copy of trusted-app-origin.ts's rules for the hosts the tests use
(canonical, local canonical, registered brand, non-default port, lookup failure), driven by `brands` and
`lookup_failed_hosts`.
"""

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import pytest
from api.companies import service as companies_service
from api.companies.service import Brand, BrandLookupFailedError, BrandResult, TeamInviteAcceptOutcome

CANONICAL = "https://app.example"


def make_brand(**overrides: Any) -> Brand:
  values: dict[str, Any] = {
    "id": "brand-1",
    "team_id": "team-1",
    "domain": "app.testbrand.example",
    "app_name": "Testbrand",
    "logo_url": None,
    "favicon_url": None,
    "brand_color": "#123456",
    "chrome_color": None,
    "font_key": "default",
    "support_email": "support@testbrand.example",
    "auth_email_from": None,
    "sender_domain": None,
    "sender_domain_status": "unverified",
    "resend_domain_id": None,
    "signup_mode": "invite_only",
  }
  values.update(overrides)
  return Brand(**values)


def normalize_host(host: str) -> str:
  """branding/resolve.ts normalizeHost."""
  h = host.strip().lower()
  colon = h.find(":")
  if colon != -1:
    h = h[:colon]
  return h.rstrip(".")


_LOCAL = {"localhost", "127.0.0.1", "[::1]", "::1"}


def _parse_host(value: str | None) -> tuple[str, str] | None:
  if not value or not value.strip():
    return None
  trimmed = value.strip()
  parts = urlsplit(trimmed if "://" in trimmed else f"https://{trimmed}")
  if parts.scheme not in ("http", "https") or parts.username or parts.password:
    return None
  if parts.path not in ("", "/") or parts.query or parts.fragment:
    return None
  hostname = (parts.hostname or "").lower().rstrip(".")
  default = "443" if parts.scheme == "https" else "80"
  port = "" if parts.port is None or str(parts.port) == default else str(parts.port)
  return hostname, port


@dataclass
class Tenancy:
  canonical: str = CANONICAL
  brands: dict[str, Brand] = field(default_factory=dict)
  lookup_failed_hosts: set[str] = field(default_factory=set)
  brand_lookups: list[str] = field(default_factory=list)
  origin_calls: list[tuple[str | None, str]] = field(default_factory=list)
  landing: str | BaseException = "/"
  landing_calls: list[tuple[UUID, str]] = field(default_factory=list)
  team_invite: TeamInviteAcceptOutcome | BaseException = field(default_factory=lambda: TeamInviteAcceptOutcome(status="invalid"))
  team_invite_calls: list[tuple[UUID, str | None, str]] = field(default_factory=list)
  redeem: str | BaseException = "accepted"
  redeem_calls: list[tuple[UUID, Any]] = field(default_factory=list)

  async def resolve_brand_result_by_host(self, host: str) -> BrandResult:
    self.brand_lookups.append(host)
    normalized = normalize_host(host)
    if normalized in self.lookup_failed_hosts:
      return BrandResult(brand=None, lookup_failed=True)
    return BrandResult(brand=self.brands.get(normalized), lookup_failed=False)

  async def resolve_brand_by_host(self, host: str) -> Brand | None:
    return (await self.resolve_brand_result_by_host(host)).brand

  def get_branding(self) -> SimpleNamespace:
    """branding/service.ts getBranding with the platform defaults the tests rely on (app name, app URL)."""
    return SimpleNamespace(app_name="Accounted", app_url=self.canonical)

  def get_canonical_app_origin(self) -> str:
    return self.canonical

  async def resolve_trusted_app_origin(self, candidate: str | None, *, on_lookup_failure: str = "throw") -> str:
    self.origin_calls.append((candidate, on_lookup_failure))
    canonical = urlsplit(self.canonical)
    canonical_hostname = (canonical.hostname or "").lower()
    canonical_port = "" if canonical.port is None else str(canonical.port)
    parsed = _parse_host(candidate)
    if parsed is None:
      return self.canonical
    hostname, port = parsed
    if hostname == canonical_hostname and port == canonical_port:
      return self.canonical
    if canonical_hostname in _LOCAL and (hostname in _LOCAL or hostname.endswith(".localhost")):
      return f"{canonical.scheme}://{hostname}{f':{port}' if port else ''}"
    if hostname == canonical_hostname or port != "":
      return self.canonical
    result = await self.resolve_brand_result_by_host(hostname)
    if result.lookup_failed:
      if on_lookup_failure == "canonical":
        return self.canonical
      raise BrandLookupFailedError(hostname)
    if result.brand is None:
      return self.canonical
    return f"https://{result.brand.domain.lower().rstrip('.')}"

  def request_host(self, headers: Any, url: str) -> str | None:
    forwarded = headers.get("x-forwarded-host") or headers.get("host")
    if forwarded:
      return forwarded
    return urlsplit(url).netloc or None

  async def resolve_request_app_origin(self, headers: Any, url: str, *, on_lookup_failure: str = "throw") -> str:
    return await self.resolve_trusted_app_origin(self.request_host(headers, url), on_lookup_failure=on_lookup_failure)

  async def build_password_reset_redirect_to(self, host: str | None) -> str:
    return f"{await self.resolve_trusted_app_origin(host)}/auth/callback?next=/reset-password"

  async def resolve_landing_destination(self, session: Any, user_id: UUID, host: str) -> str:
    self.landing_calls.append((user_id, host))
    if isinstance(self.landing, BaseException):
      raise self.landing
    return self.landing

  async def accept_pending_team_invite_by_token(self, session: Any, user_id: UUID, email: str | None, token: str) -> TeamInviteAcceptOutcome:
    self.team_invite_calls.append((user_id, email, token))
    if isinstance(self.team_invite, BaseException):
      raise self.team_invite
    return self.team_invite

  async def redeem_company_invitation(self, session: Any, user_id: UUID, invite: Any) -> str:
    self.redeem_calls.append((user_id, invite))
    if isinstance(self.redeem, BaseException):
      raise self.redeem
    return self.redeem


@pytest.fixture
def tenancy(monkeypatch: pytest.MonkeyPatch) -> Tenancy:
  doubles = Tenancy()
  for name in (
    "resolve_brand_result_by_host",
    "resolve_brand_by_host",
    "get_canonical_app_origin",
    "get_branding",
    "resolve_trusted_app_origin",
    "request_host",
    "resolve_request_app_origin",
    "build_password_reset_redirect_to",
    "resolve_landing_destination",
    "accept_pending_team_invite_by_token",
  ):
    monkeypatch.setattr(companies_service, name, getattr(doubles, name))
  monkeypatch.setattr(companies_service, "normalize_host", normalize_host)
  # The auth callback imports tenancy's claim by name (api.companies.pending_invites, a stub until tenancy lands).
  monkeypatch.setattr("api.auth.callback.redeem_company_invitation", doubles.redeem_company_invitation)
  return doubles
