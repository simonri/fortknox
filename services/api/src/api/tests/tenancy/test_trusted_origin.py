"""Port of src/lib/domains/__tests__/trusted-app-origin.test.ts (12 cases; 11 ported, 1 dropped).

NEXT_PUBLIC_APP_URL is FORTKNOX_FRONTEND_BASE_URL; resolveBrandResultByHost is replaced on the module as the TS
vi.mock did; a `Request` is a Starlette request built from its ASGI scope.

Dropped: "trusts this deployment's own Vercel hostnames, but no other *.vercel.app": Fortknox has no Vercel
deployment-own hosts (DECISIONS.md tenancy.api.01).
"""

from types import SimpleNamespace
from typing import Any

import pytest
from api.companies import trusted_origin
from api.companies.branding import BrandLookup
from api.companies.trusted_origin import (
  BrandLookupFailedError,
  build_password_reset_redirect_to,
  get_canonical_app_origin,
  request_host,
  resolve_request_app_origin,
  resolve_trusted_app_origin,
)
from api.settings import settings
from fastapi import Request

REGISTERED = {"portal.brand.test", "books.partner.test"}
CANONICAL = "https://app.accounted.test"


class Registry:
  def __init__(self) -> None:
    self.calls: list[str] = []
    self.failed = False

  async def __call__(self, host: str, *, session: Any = None) -> BrandLookup:
    self.calls.append(host)
    if self.failed:
      return BrandLookup(None, True)
    return BrandLookup(SimpleNamespace(domain=host) if host in REGISTERED else None, False)  # type: ignore[arg-type]


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Registry:
  fake = Registry()
  monkeypatch.setattr(trusted_origin, "resolve_brand_result_by_host", fake)
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", CANONICAL)
  return fake


def request(url_host: str, path: str, headers: dict[str, str] | None = None) -> Request:
  return Request(
    {
      "type": "http",
      "method": "GET",
      "scheme": "https",
      "server": (url_host, 443),
      "path": path,
      "query_string": b"",
      "headers": [(k.encode(), v.encode()) for k, v in (headers or {}).items()],
    }
  )


@pytest.mark.asyncio
class TestTrustedApplicationOrigins:
  async def test_uses_an_exact_registered_brand_host_over_https(self, registry: Registry) -> None:
    assert await resolve_trusted_app_origin("https://portal.brand.test") == "https://portal.brand.test"
    assert await resolve_trusted_app_origin("PORTAL.BRAND.TEST.") == "https://portal.brand.test"
    assert "portal.brand.test" in registry.calls

  async def test_rejects_spoofed_credential_suffix_and_non_default_port_hosts(self, registry: Registry) -> None:
    for candidate in (
      "https://portal.brand.test.attacker.test",
      "https://portal.brand.test@attacker.test",
      "https://child.portal.brand.test",
      "https://portal.brand.test:444",
    ):
      assert await resolve_trusted_app_origin(candidate) == CANONICAL, candidate

  async def test_falls_back_to_the_canonical_origin_when_the_host_is_not_registered(self, registry: Registry) -> None:
    assert await resolve_trusted_app_origin("https://unregistered.test") == CANONICAL
    assert await resolve_trusted_app_origin(None) == CANONICAL

  async def test_does_not_consult_the_registry_for_the_canonical_host_itself(self, registry: Registry) -> None:
    assert await resolve_trusted_app_origin("app.accounted.test") == CANONICAL
    assert registry.calls == []

  async def test_refuses_with_brand_lookup_failed_error_when_the_brands_lookup_fails(self, registry: Registry) -> None:
    registry.failed = True
    with pytest.raises(BrandLookupFailedError) as raised:
      await resolve_trusted_app_origin("https://portal.brand.test")
    assert (raised.value.code, raised.value.status) == ("TRANSIENT_ERROR", 503)
    # The canonical host never consults the registry, so it is unaffected.
    assert await resolve_trusted_app_origin("app.accounted.test") == CANONICAL
    # Redirect-only callers opt into the canonical fallback explicitly.
    assert await resolve_trusted_app_origin("https://portal.brand.test", on_lookup_failure="canonical") == CANONICAL

  async def test_lets_a_local_canonical_trust_other_local_hosts_and_ports_on_the_same_scheme(self, registry: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "http://localhost:3000")
    assert await resolve_trusted_app_origin("localhost:3001") == "http://localhost:3001"
    assert await resolve_trusted_app_origin("http://127.0.0.1:3000") == "http://127.0.0.1:3000"
    assert await resolve_trusted_app_origin("lane.localhost:3002") == "http://lane.localhost:3002"
    assert registry.calls == []

    # A hosted canonical grants nothing to local hosts.
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", CANONICAL)
    assert await resolve_trusted_app_origin("localhost:3001") == CANONICAL

  async def test_normalises_the_canonical_url_to_its_origin_and_has_a_local_safe_fallback(self, registry: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "https://app.accounted.test/base?ignored=yes")
    assert get_canonical_app_origin() == CANONICAL
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "javascript:alert(1)")
    assert get_canonical_app_origin() == "http://localhost:3000"

  async def test_reads_the_forwarded_host_first_then_host_then_the_request_url(self, registry: Registry) -> None:
    assert request_host(request("internal", "/api/x", {"host": "internal", "x-forwarded-host": "portal.brand.test"})) == "portal.brand.test"
    assert request_host(request("internal", "/api/x", {"host": "books.partner.test"})) == "books.partner.test"
    assert request_host(request("portal.brand.test", "/api/x")) == "portal.brand.test"

  async def test_resolves_a_request_through_the_registry_and_ignores_an_unregistered_forwarded_host(self, registry: Registry) -> None:
    registered = request("internal", "/api/company/members/invite", {"x-forwarded-host": "portal.brand.test"})
    spoofed = request("portal.brand.test", "/api/company/members/invite", {"x-forwarded-host": "attacker.test"})
    assert await resolve_request_app_origin(registered) == "https://portal.brand.test"
    assert await resolve_request_app_origin(spoofed) == CANONICAL


@pytest.mark.asyncio
class TestPasswordResetCallback:
  async def test_keeps_a_registered_brand_callback_on_the_brand_domain(self, registry: Registry) -> None:
    assert await build_password_reset_redirect_to("portal.brand.test") == "https://portal.brand.test/auth/callback?next=/reset-password"

  async def test_uses_the_canonical_callback_for_an_unknown_host(self, registry: Registry) -> None:
    assert await build_password_reset_redirect_to("attacker.test") == f"{CANONICAL}/auth/callback?next=/reset-password"
