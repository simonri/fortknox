"""Port of tests/proxy.test.ts: the two 503 guards at the top of Accounted's src/proxy.ts.

'supabase environment proxy guard' (5 cases) is dropped as Supabase/Next plumbing (PLAN 6.1): it refused requests
when the NEXT_PUBLIC_SUPABASE_URL/ANON_KEY build-time values (or their Docker sentinels) were missing from the
bundle. Fortknox has no such values; api.settings refuses to boot in production without the Auth0 configuration, so
a misconfigured deployment never serves (DECISIONS 2026-11-16, auth.api.03).

'production white-label proxy guard': the matcher case runs against the proxy matcher Fortknox kept
(api.auth.proxy_csp.proxy_matches). The other cases are the guard's verdict for each request, through tenancy's
stub api.companies.service.uses_forbidden_white_label_backend (production-white-label-backend.ts, tenancy.api.04):
True where the proxy answered the empty no-store 503 and logged `operation: white_label_backend_guard`, False where it
handed the request on to session handling. Tenancy wires the guard into the session gate and pins that response when
it ports the file (DECISIONS 2026-11-16); the inputs here are Accounted's own hosts and projects, which tenancy's port
carries or renames together with these cases.

TestWhiteLabelGuardWiring pins what the proxy did with a True verdict, on the real app: an empty no-store 503 before
session handling, one error log (`operation: white_label_backend_guard`, alert, the request URL's hostname, the
backend classification), and the request URL's host as the input, never x-forwarded-host. The gate must call the guard
through the api.companies.service module, so the patch here reaches it.
"""

from urllib.parse import urlsplit

import httpx
import pytest
import structlog
from api.auth.proxy_csp import proxy_matches
from api.companies import service as companies_service
from api.companies.service import uses_forbidden_white_label_backend

STAGING_URL = "https://metjnjrhvujscngnpzdv.supabase.co"
PRODUCTION_URL = "https://pwxtzglxptnnvjrpixpg.supabase.co"
HOSTED_PROJECT_ID = "prj_zOvCFaOMXS166cUY5VYEGHKke00X"

needs_guard = pytest.mark.needs_stub("api.companies.service.uses_forbidden_white_label_backend")


def blocked(url: str, backend_url: str | None = STAGING_URL, *, custom_domain_hosts: str | None = None, project_id: str | None = None) -> bool:
  """Whether the proxy refused `url`: the guard reads the request URL's own hostname."""
  hostname = urlsplit(url).hostname or ""
  return uses_forbidden_white_label_backend(hostname, backend_url, custom_domain_hosts=custom_domain_hosts, project_id=project_id)


class TestProductionWhiteLabelProxyGuard:
  @pytest.mark.parametrize("pathname", ["/login", "/auth/callback", "/api/health"])
  def test_covers_the_application_request_path(self, pathname: str) -> None:
    assert proxy_matches(pathname) is True

  @needs_guard
  def test_returns_a_non_cacheable_empty_503_before_session_handling(self) -> None:
    assert blocked("https://brand-a.accounted.se/login") is True

  # The message says non-production rather than staging because the guard asserts the production project: a project
  # it has never heard of fails the same way.
  @needs_guard
  def test_logs_the_same_guard_event_for_a_project_it_has_never_heard_of(self) -> None:
    assert blocked("https://brand-c.accounted.se/login", "https://qqqqqqqqqqqqqqqqqqqq.supabase.co") is True

  # The 2026-08-26 incident: a host missing from the protected-host list used to pass.
  @needs_guard
  def test_blocks_a_hosted_brand_nobody_remembered_to_classify(self) -> None:
    assert blocked("https://brand-e.accounted.se/login") is True

  @needs_guard
  def test_blocks_the_canonical_app_host_on_the_same_backend(self) -> None:
    assert blocked("https://app.accounted.se/login") is True

  @needs_guard
  def test_does_not_treat_an_unclassified_custom_domain_as_production(self) -> None:
    assert blocked("https://demo.partner-brand.se/login") is False

  @needs_guard
  def test_blocks_an_env_listed_custom_domain(self) -> None:
    assert blocked("https://app.brand-g.se/login", custom_domain_hosts="app.brand-g.se") is True

  # Fail closed: the hosted project without a custom-domain inventory serves none of them from a non-production
  # backend.
  @needs_guard
  def test_blocks_every_custom_domain_on_the_hosted_project_without_an_inventory(self) -> None:
    assert blocked("https://app.brand-g.se/login", project_id=HOSTED_PROJECT_ID) is True

  @needs_guard
  @pytest.mark.parametrize("url", ["https://erp-base-git-add-white-label-infra.vercel.app/login", "http://localhost:3000/login"])
  def test_leaves_the_preview_or_local_request_alone(self, url: str) -> None:
    assert blocked(url) is False

  @needs_guard
  def test_allows_the_production_host_once_it_is_on_the_production_backend(self) -> None:
    assert blocked("https://brand-a.accounted.se/login", PRODUCTION_URL) is False

  # x-forwarded-host is never an input: the verdict follows the request URL's host whatever the header says.
  @needs_guard
  def test_uses_the_request_url_host_and_ignores_x_forwarded_host(self) -> None:
    assert blocked("https://preview.vercel.app/login") is False
    assert blocked("https://brand-a.accounted.se/login") is True


GUARD_MESSAGE = "Blocked production white-label host from a non-production backend"


@pytest.mark.asyncio
@needs_guard
class TestWhiteLabelGuardWiring:
  async def test_answers_an_empty_non_cacheable_503_and_logs_the_guard_event(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def guard(request_hostname: str, backend_url: str | None, **_: object) -> bool:
      seen.append(request_hostname)
      return True

    monkeypatch.setattr(companies_service, "uses_forbidden_white_label_backend", guard)
    with structlog.testing.capture_logs() as logs:
      response = await client.get("/user/preferences", headers={"host": "brand-a.accounted.se", "x-forwarded-host": "preview.vercel.app"})

    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert response.content == b""
    assert seen and set(seen) == {"brand-a.accounted.se"}
    events = [entry for entry in logs if entry.get("event") == GUARD_MESSAGE]
    assert len(events) == 1
    assert events[0]["log_level"] == "error"
    assert {k: events[0][k] for k in ("alert", "operation", "requestHostname", "backendClassification")} == {
      "alert": True,
      "operation": "white_label_backend_guard",
      "requestHostname": "brand-a.accounted.se",
      "backendClassification": "non_production",
    }

  async def test_hands_the_request_on_to_session_handling_when_the_backend_is_allowed(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(companies_service, "uses_forbidden_white_label_backend", lambda *_args, **_kwargs: False)
    with structlog.testing.capture_logs() as logs:
      response = await client.get("/user/preferences", headers={"host": "demo.partner-brand.se"})

    assert response.status_code != 503
    assert not [entry for entry in logs if entry.get("event") == GUARD_MESSAGE]
