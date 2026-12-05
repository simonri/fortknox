"""Accounted's src/lib/supabase/__tests__/middleware.test.ts against api.auth.proxy.update_session (the session gate).

The TS mocked the Supabase client; here the gate's lookups are a double (`Gate`) with the same knobs:
- `user` is the verified caller (GateUser). Its factor state is the token's has_verified_factor claim (the TS's
  server-side `factors` list from getUser); the identity-provider fallback for a token without the claim is counted
  in `idp_calls`, the TS's listFactors / getAuthenticatorAssuranceLevel spies.
- the token's `aal` is UserInfo.aal (getClaims' signature-verified claim): no claim fails closed. The token is
  verified before the gate runs (a failed verification is no user), so the "getClaims reports error/throw" cases run
  against the failure Fortknox can have there: the identity provider lookup for a claim-less token reports an error
  or throws (the real require_auth.has_verified_factor, `real_factor_lookup`), which must still step up or 403.
- the session-timeout cookie is the Redis slot of (user, session) (`store`), the auth-method hint stays a cookie.
- `company`, the byrå/brand/client rows, the host brand and the allowlist answer are the TS's mocked query results.

Dropped (19 of 125 at f55bc8614), with no counterpart under bearer tokens: the Supabase cookie plumbing ("carries the
cookies that clear a dead session", "carries the rotated auth cookie instead of re-minting it next request", "carries
the rotated auth cookie on the 403", "treats a dead refresh token on an API call as signed out", "logs the refused
refresh auth-js reports as one quiet line"), the forwarded no-verified-factor verdict (4) and active-company verdict
(6), and the Supabase session cookie's options, its Secure-over-https case, the legacy rewrite and the GoTrue fetch (4).
"""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest
from api.auth.identity import IdentityError, InMemoryIdentityProvider
from api.auth.proxy import BooksGate, GateUser, HostBrand, ProxyRequest, ProxyResponse, ResolvedCompany, update_session
from api.auth.schemas import UserInfo
from api.auth.session_timeout import create_session_timeout_state, now_ms, sign_session_timeout_state, verify_session_timeout_state
from api.companies.no_company_routes import ACCOUNT_DELETION_PATH
from api.settings import Environment, settings
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

ORIGIN = "http://localhost:3000"
SESSION_TIMEOUT_REASON = "x-session-timeout-reason"
SESSION_HEADER = {"authorization": "Bearer web-session"}
TIMING_RE = r"^mw-auth;dur=\d+, mw-session;dur=\d+, mw-company;dur=\d+, mw-mfa;dur=\d+, mw-total;dur=\d+$"


def make_user(
  *, factor: bool = False, aal: str | None = None, app_metadata: dict[str, Any] | None = None, email: str | None = None, claim: bool = True
) -> GateUser:
  info = UserInfo(
    sub="auth0|user-1",
    email=email,
    app_metadata=app_metadata or {},
    aal=aal,
    session_id="session-1",
    has_verified_factor=factor if claim else None,
  )
  return GateUser(id="user-1", email=email, info=info)


SIGNED_IN = make_user()
# A user whose server-side record carries a verified TOTP factor.
MFA_USER = make_user(factor=True)


def normalize_host(host: str) -> str:
  """branding/resolve.ts normalizeHost."""
  h = host.strip().lower()
  if ":" in h:
    h = h[: h.index(":")]
  return h.rstrip(".")


@dataclass
class Gate:
  """The gate's lookups, answering from the knobs below (the TS's mocked Supabase state)."""

  platform_url: str = "https://app.gnubok.se"
  company: ResolvedCompany = field(default_factory=lambda: ResolvedCompany("company-1", "sv", degraded=False))
  byra_roles: list[str] = field(default_factory=list)
  byra_domains: list[str] = field(default_factory=list)
  canonical_company: bool | None = False
  client_company: bool | None = False
  host_brand: HostBrand | None = None
  allowlisted: bool = False
  allowlist_calls: list[tuple[str, str]] = field(default_factory=list)
  auto_logout: bool | None = False
  store: dict[tuple[str, str | None], str] = field(default_factory=dict)
  idp_factor: bool = False
  idp_calls: int = 0
  # Ask the real api.auth.require_auth.has_verified_factor (the identity provider fallback) instead of `idp_factor`.
  real_factor_lookup: bool = False
  # users.has_password (POST /account/password sets it); None: the read failed.
  password_set: bool | None = False
  books_gate: BooksGate = field(default_factory=lambda: BooksGate("pass"))
  # The login stored BankID CompanyRoles for the user (bankid_enrichment).
  bankid_enrichment: bool = False
  # Every lookup the gate made (the TS's createServerClient / rpc spies).
  calls: list[str] = field(default_factory=list)

  def normalize_host(self, host: str) -> str:
    return normalize_host(host)

  async def has_verified_factor(self, user: GateUser) -> bool | None:
    if self.real_factor_lookup:
      from api.auth.require_auth import has_verified_factor

      return await has_verified_factor(user.info)
    if user.info.has_verified_factor is not None:
      return user.info.has_verified_factor
    self.idp_calls += 1
    return self.idp_factor

  async def has_set_password(self, user_id: str) -> bool | None:
    return self.password_set

  async def get_session_state(self, user_id: str, session_id: str | None) -> str | None:
    self.calls.append("get_session_state")
    return self.store.get((user_id, session_id))

  async def set_session_state(self, user_id: str, session_id: str | None, value: str) -> None:
    self.store[(user_id, session_id)] = value

  async def clear_session_state(self, user_id: str, session_id: str | None) -> None:
    self.store.pop((user_id, session_id), None)

  async def auto_logout_preference(self, user_id: str) -> bool | None:
    return self.auto_logout

  async def resolve_company(self, user_id: str) -> ResolvedCompany:
    self.calls.append("resolve_company")
    return self.company

  async def is_byra_member(self, user_id: str) -> bool:
    return bool(self.byra_roles or self.byra_domains)

  async def has_bankid_enrichment(self, user_id: str) -> bool:
    return self.bankid_enrichment

  async def byra_brand_domains(self, user_id: str) -> list[str] | None:
    return list(self.byra_domains)

  async def has_canonical_homed_company(self, user_id: str) -> bool | None:
    return self.canonical_company

  async def resolve_brand_by_host(self, host: str) -> HostBrand | None:
    return self.host_brand

  async def has_company_under_team(self, user_id: str, team_id: str) -> bool | None:
    return self.client_company

  async def is_email_on_brand_allowlist(self, brand_id: str, email: str) -> bool:
    self.allowlist_calls.append((brand_id, email))
    return self.allowlisted

  def decide_books_gate(self, *, pathname: str, search: str, cookie_company_id: str | None, active_company_id: str) -> BooksGate:
    return self.books_gate


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
  monkeypatch.setattr(settings, "REQUIRE_MFA", "")
  monkeypatch.setattr(settings, "SELF_HOSTED", "")
  monkeypatch.setattr(settings, "SESSION_TIMEOUT_SECRET", "middleware-test-secret")
  monkeypatch.setattr(settings, "SESSION_IDLE_TIMEOUT_MS", None)
  monkeypatch.setattr(settings, "SESSION_ABSOLUTE_TIMEOUT_MS", None)
  monkeypatch.setattr(settings, "SESSION_WARNING_MS", None)
  monkeypatch.setattr(settings, "EXPOSE_TIMING_HEADERS", None)
  monkeypatch.setattr(settings, "ENV", Environment.testing)
  yield monkeypatch


@pytest.fixture
def gate() -> Gate:
  return Gate()


async def run(
  gate: Gate,
  user: GateUser | None,
  path: str,
  *,
  headers: dict[str, str] | None = None,
  cookies: dict[str, str] | None = None,
  origin: str = ORIGIN,
  method: str = "GET",
) -> ProxyResponse:
  return await update_session(ProxyRequest(url=f"{origin}{path}", headers=headers or {}, cookies=cookies or {}, method=method), user, gate)


def url_of(response: ProxyResponse) -> tuple[str, dict[str, str], list[str]]:
  assert response.location is not None
  parts = urlsplit(response.location)
  pairs = parse_qsl(parts.query, keep_blank_values=True)
  return parts.path, dict(pairs), [k for k, _ in pairs]


# ── session timeout enforcement ─────────────────────────────────────────────────────────────────────────────


class TestSessionTimeoutEnforcement:
  @pytest.fixture(autouse=True)
  def timeouts(self, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "SESSION_IDLE_TIMEOUT_MS", "30000")
    env.setattr(settings, "SESSION_ABSOLUTE_TIMEOUT_MS", "60000")
    env.setattr(settings, "SESSION_WARNING_MS", "10000")

  def signed(
    self,
    *,
    started_at: int | None = None,
    last_activity_at: int | None = None,
    method: str = "password",
    session_id: str | None = "session-1",
    auto_logout: bool = True,
    legacy: bool = False,
  ) -> str:
    value = create_session_timeout_state(user_id="user-1", session_id=session_id, method=method, auto_logout=auto_logout, now=started_at or now_ms())  # type: ignore[arg-type]
    if last_activity_at is not None:
      value["lastActivityAt"] = last_activity_at
    if legacy:
      del value["autoLogout"]
    signed = sign_session_timeout_state(value)
    assert signed
    return signed

  def stored(self, gate: Gate) -> dict[str, Any] | None:
    return verify_session_timeout_state(gate.store.get(("user-1", "session-1")))

  async def test_initializes_a_signed_session_bound_state_for_an_existing_session(self, gate: Gate) -> None:
    response = await run(gate, SIGNED_IN, "/settings/tax", cookies={"gnubok-auth-method": "bankid"})
    assert response.status == 200
    state = self.stored(gate)
    assert state is not None
    assert (state["userId"], state["sessionId"], state["method"]) == ("user-1", "session-1", "bankid")
    hint = response.cookie("gnubok-auth-method")
    assert hint is not None and hint.value == ""

  async def test_rejects_a_tampered_state_and_ends_only_the_current_session(self, gate: Gate) -> None:
    gate.store[("user-1", "session-1")] = "tampered.value"
    response = await run(gate, SIGNED_IN, "/settings/tax")
    assert response.status == 307
    assert url_of(response)[1]["reason"] == "absolute"
    # Accounted signed the session out locally; here the refused state stays, so the session keeps being refused,
    # and only this session's slot is touched.
    assert gate.store == {("user-1", "session-1"): "tampered.value"}
    assert (await run(gate, SIGNED_IN, "/invoices")).status == 307

  async def test_redirects_an_idle_session_with_its_original_method_and_deep_link(self, gate: Gate) -> None:
    now = now_ms()
    gate.store[("user-1", "session-1")] = self.signed(started_at=now - 40_000, last_activity_at=now - 30_000, method="bankid")
    response = await run(gate, SIGNED_IN, "/reports/vat?period=2026-01")
    path, params, _ = url_of(response)
    assert path == "/login"
    assert params["reason"] == "idle"
    assert params["method"] == "bankid"
    assert params["next"] == "/reports/vat?period=2026-01"
    assert response.headers["Cache-Control"] == "no-store"

  async def test_gives_absolute_expiry_precedence_and_returns_structured_api_errors(self, gate: Gate) -> None:
    now = now_ms()
    gate.store[("user-1", "session-1")] = self.signed(started_at=now - 60_000, last_activity_at=now - 30_000)
    response = await run(gate, SIGNED_IN, "/api/invoices")
    assert response.status == 401
    assert response.headers[SESSION_TIMEOUT_REASON] == "absolute"
    assert response.body is not None
    assert response.body["error"]["code"] == "SESSION_EXPIRED"
    assert response.body["error"]["reason"] == "absolute"

  async def test_does_not_let_a_forged_authorization_header_bypass_normal_apis(self, gate: Gate) -> None:
    now = now_ms()
    gate.store[("user-1", "session-1")] = self.signed(last_activity_at=now - 30_000, started_at=now - 40_000)
    headers = {"authorization": "Bearer forged"}
    assert (await run(gate, SIGNED_IN, "/api/invoices", headers=headers)).status == 401
    assert (await run(gate, SIGNED_IN, "/api/v1/companies/c1/invoices", headers=headers)).status == 200

  async def test_mints_the_state_with_the_auto_logout_opt_out_default_for_new_sessions(self, gate: Gate) -> None:
    response = await run(gate, SIGNED_IN, "/settings/tax")
    assert response.status == 200
    state = self.stored(gate)
    assert state is not None and state["autoLogout"] is False

  async def test_snapshots_an_opted_in_preference_at_mint_time(self, gate: Gate) -> None:
    gate.auto_logout = True
    await run(gate, SIGNED_IN, "/settings/tax")
    state = self.stored(gate)
    assert state is not None and state["autoLogout"] is True

  async def test_persists_no_snapshot_when_the_preference_read_fails(self, gate: Gate) -> None:
    gate.auto_logout = None
    response = await run(gate, SIGNED_IN, "/settings/tax")
    # Unknown preference: nothing minted, nobody logged out; the next request retries the read.
    assert response.status == 200
    assert gate.store == {}

  async def test_never_logs_out_a_session_that_has_not_opted_in(self, gate: Gate) -> None:
    now = now_ms()
    gate.store[("user-1", "session-1")] = self.signed(started_at=now - 600_000, last_activity_at=now - 600_000, auto_logout=False)
    response = await run(gate, SIGNED_IN, "/reports/vat")
    assert response.status == 200

  async def test_upgrades_a_pre_toggle_state_in_place_instead_of_treating_it_as_forged(self, gate: Gate) -> None:
    gate.auto_logout = True
    started_at = now_ms() - 5_000
    gate.store[("user-1", "session-1")] = self.signed(started_at=started_at, legacy=True)
    response = await run(gate, SIGNED_IN, "/settings/tax")
    assert response.status == 200
    upgraded = self.stored(gate)
    assert upgraded is not None
    # Timers survive the upgrade: only the opt-in snapshot is added.
    assert (upgraded["startedAt"], upgraded["autoLogout"]) == (started_at, True)

  async def test_clears_a_refused_state_that_is_not_bound_to_a_session(self, gate: Gate) -> None:
    # Fortknox-only: a token without a session id (a dev token) keys one slot for all of the user's sessions, so a
    # refused state there is cleared (Accounted's cookie clear) and the next sign-in starts a fresh window.
    unbound = GateUser(id="user-1", email=None, info=SIGNED_IN.info.model_copy(update={"session_id": None}))
    now = now_ms()
    gate.store[("user-1", None)] = self.signed(started_at=now - 60_000, last_activity_at=now - 30_000, session_id=None)
    assert (await run(gate, unbound, "/api/invoices")).status == 401
    assert ("user-1", None) not in gate.store
    assert (await run(gate, unbound, "/api/invoices")).status == 200

    gate.store[("user-1", None)] = "tampered.value"
    assert (await run(gate, unbound, "/settings/tax")).status == 307
    assert ("user-1", None) not in gate.store

  async def test_starts_a_new_timeout_window_when_the_session_changes(self, gate: Gate) -> None:
    gate.store[("user-1", "session-1")] = self.signed(session_id="old-session")
    response = await run(gate, SIGNED_IN, "/settings/tax")
    assert response.status == 200
    renewed = self.stored(gate)
    assert renewed is not None and renewed["sessionId"] == "session-1"


# ── anonymous access to agent-discovery and docs surfaces ───────────────────────────────────────────────────


class TestAgentDiscoveryAndDocs:
  @pytest.mark.parametrize("path", ["/llms.txt", "/llms-full.txt", "/docs/api", "/docs/api.md", "/docs/api/reference.md", "/docs/api/cookbook/quickstart.md"])
  async def test_serves_the_path_without_a_login_bounce(self, gate: Gate, path: str) -> None:
    response = await run(gate, None, path)
    assert response.status != 307
    assert response.location is None

  async def test_does_not_treat_a_docs_prefix_on_another_route_as_public(self, gate: Gate) -> None:
    response = await run(gate, None, "/docsy-dashboard")
    assert response.status == 307
    assert url_of(response)[0] == "/login"

  async def test_serves_docs_to_a_signed_in_user_without_redirecting_away(self, gate: Gate) -> None:
    assert (await run(gate, SIGNED_IN, "/docs/api")).status != 307


# ── protected route bounce to /login ────────────────────────────────────────────────────────────────────────


class TestProtectedRouteBounce:
  async def test_preserves_the_deep_link_the_anonymous_user_was_heading_for(self, gate: Gate) -> None:
    response = await run(gate, None, "/settings/tax")
    assert response.status == 307
    path, params, _ = url_of(response)
    assert path == "/login"
    assert params["next"] == "/settings/tax"

  async def test_does_not_leak_the_original_query_string_onto_login(self, gate: Gate) -> None:
    path, params, keys = url_of(await run(gate, None, "/settings/billing?success=1"))
    assert path == "/login"
    assert "success" not in params
    assert keys == ["next"]
    assert params["next"] == "/settings/billing?success=1"

  async def test_keeps_org_number_on_a_logged_out_onboarding_link(self, gate: Gate) -> None:
    path, params, _ = url_of(await run(gate, None, "/onboarding?org_number=5566778899"))
    assert path == "/login"
    assert params["next"] == "/onboarding?org_number=5566778899"

  async def test_sends_no_destination_parameter_when_the_target_is_the_dashboard_root(self, gate: Gate) -> None:
    assert (await run(gate, None, "/")).location == f"{ORIGIN}/login"

  async def test_drops_a_request_path_that_normalises_to_a_protocol_relative_url(self, gate: Gate) -> None:
    path, params, _ = url_of(await run(gate, None, "/..//evil.com"))
    assert path == "/login"
    assert "next" not in params


# ── authenticated user landing on /login or /register ───────────────────────────────────────────────────────


class TestSignedInOnAuthPages:
  async def test_honours_next_instead_of_discarding_the_query_string(self, gate: Gate) -> None:
    assert (await run(gate, SIGNED_IN, "/login?next=%2Fsettings%2Ftax")).location == f"{ORIGIN}/settings/tax"

  async def test_honours_next_on_register_too(self, gate: Gate) -> None:
    assert (await run(gate, SIGNED_IN, "/register?next=%2Fsettings%2Ftax")).location == f"{ORIGIN}/settings/tax"

  async def test_falls_back_to_the_dashboard_when_there_is_no_destination(self, gate: Gate) -> None:
    assert (await run(gate, SIGNED_IN, "/login")).location == f"{ORIGIN}/"

  async def test_rejects_an_absolute_url_as_the_destination(self, gate: Gate) -> None:
    assert (await run(gate, SIGNED_IN, "/login?next=https%3A%2F%2Fevil.com%2Fx")).location == f"{ORIGIN}/"

  async def test_rejects_a_protocol_relative_destination(self, gate: Gate) -> None:
    assert (await run(gate, SIGNED_IN, "/login?next=%2F%2Fevil.com")).location == f"{ORIGIN}/"

  async def test_rejects_an_encoded_traversal_that_normalises_off_origin(self, gate: Gate) -> None:
    for hostile in ("%2F..%2F%2Fevil.com", "%2F%252e%252e%2F%2Fevil.com"):
      assert (await run(gate, SIGNED_IN, f"/login?next={hostile}")).location == f"{ORIGIN}/"

  async def test_still_bounces_auth_and_sandbox_to_the_dashboard_query_and_all(self, gate: Gate) -> None:
    assert (await run(gate, SIGNED_IN, "/sandbox?next=%2Fsettings%2Ftax")).location == f"{ORIGIN}/"
    assert (await run(gate, SIGNED_IN, "/auth/callback?next=%2Fsettings%2Ftax")).location == f"{ORIGIN}/"

  async def test_lets_an_authenticated_email_change_confirmation_reach_the_callback(self, gate: Gate) -> None:
    response = await run(gate, SIGNED_IN, "/auth/callback?token_hash=abc&type=email_change")
    assert response.status != 307
    assert response.location is None

  async def test_lets_an_authenticated_email_change_link_wait_on_the_confirm_page(self, gate: Gate) -> None:
    for query in ("type=email_change", "flow=email_change&type=email_change"):
      response = await run(gate, SIGNED_IN, f"/auth/confirm?{query}")
      assert response.status != 307
      assert response.location is None
    # Any other emailed link's confirm page is an /auth page: a signed-in visitor goes to the dashboard.
    assert (await run(gate, SIGNED_IN, "/auth/confirm?type=recovery")).location == f"{ORIGIN}/"

  async def test_lets_an_anonymous_visitor_reach_the_confirm_page(self, gate: Gate) -> None:
    response = await run(gate, None, "/auth/confirm?next=%2Freset-password&type=recovery")
    assert response.status != 307
    assert response.location is None

  async def test_lets_an_authenticated_stock_email_change_redirect_reach_the_callback(self, gate: Gate) -> None:
    for query in (
      "flow=email_change&message=Confirmation+link+accepted",
      "flow=email_change&code=pkce",
      "flow=email_change&error=access_denied&error_code=otp_expired",
    ):
      response = await run(gate, SIGNED_IN, f"/auth/callback?{query}")
      assert response.status != 307
      assert response.location is None

  async def test_lets_an_authenticated_user_see_the_email_change_status_page(self, gate: Gate) -> None:
    response = await run(gate, SIGNED_IN, "/auth/email-change?status=done")
    assert response.status != 307
    assert response.location is None

  async def test_still_bounces_other_authenticated_token_types_off_the_callback(self, gate: Gate) -> None:
    assert (await run(gate, SIGNED_IN, "/auth/callback?token_hash=abc&type=signup")).location == f"{ORIGIN}/"
    assert (await run(gate, SIGNED_IN, "/auth/confirm?type=signup")).location == f"{ORIGIN}/"

  # The callback holds a hook-built link's token and sends the browser to /auth/confirm, whose button posts back to
  # the callback with the same query: both legs must pass for a signed-in user too.
  async def test_lets_an_authenticated_email_change_link_reach_the_confirm_page_and_post_its_click(self, gate: Gate) -> None:
    for response in [
      await run(gate, SIGNED_IN, "/auth/confirm?flow=email_change&type=email_change"),
      await run(gate, SIGNED_IN, "/auth/callback?flow=email_change&type=email_change", method="POST"),
    ]:
      assert response.status != 307
      assert response.location is None


# ── MFA step-up and forced enrolment ────────────────────────────────────────────────────────────────────────


class TestMfaStepUpBounce:
  @pytest.fixture(autouse=True)
  def required(self, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "REQUIRE_MFA", "true")

  # Verified factor on the server-side user, single-factor token.
  USER = make_user(factor=True, aal="aal1")

  async def test_preserves_the_destination_as_return_to(self, gate: Gate) -> None:
    path, params, keys = url_of(await run(gate, self.USER, "/reports/vat?period=2026-01"))
    assert path == "/mfa/verify"
    assert params["returnTo"] == "/reports/vat?period=2026-01"
    assert keys == ["returnTo"]

  async def test_still_fires_the_step_up_when_the_request_carries_its_own_return_to(self, gate: Gate) -> None:
    assert url_of(await run(gate, self.USER, "/settings/tax?returnTo=%2Fanywhere"))[0] == "/mfa/verify"

  async def test_does_not_reflect_a_request_path_that_normalises_off_origin(self, gate: Gate) -> None:
    path, params, _ = url_of(await run(gate, self.USER, "/..//evil.com"))
    assert path == "/mfa/verify"
    assert "returnTo" not in params

  async def test_decides_on_the_server_side_factor_state_never_on_a_client_view(self, gate: Gate) -> None:
    # The factor state is the verified token's claim; the identity provider is not even asked.
    assert url_of(await run(gate, self.USER, "/invoices"))[0] == "/mfa/verify"
    assert gate.idp_calls == 0

  @pytest.mark.parametrize("failure", ["error", "throw"])
  async def test_fails_closed_when_the_assurance_level_cannot_be_read(self, gate: Gate, idp: InMemoryIdentityProvider, failure: str) -> None:
    # getClaims reporting an error or throwing left the gate unable to tell the session's assurance. Fortknox's
    # verified token always reaches the gate; what can fail is the factor state of a token minted without the claim:
    # the identity provider reports an error or throws, has_verified_factor answers None, and the gate steps up.
    idp.fail["list_factors"] = IdentityError("upstream unavailable", status=503) if failure == "error" else OSError("network down")
    gate.real_factor_lookup = True
    with capture_logs() as logs:
      response = await run(gate, make_user(claim=False, aal="aal1"), "/invoices")
    assert url_of(response)[0] == "/mfa/verify"
    assert len(idp.calls_to("list_factors")) == 1
    assert any(entry["log_level"] == "error" for entry in logs)

  async def test_fails_closed_when_the_verified_claims_carry_no_aal(self, gate: Gate) -> None:
    assert url_of(await run(gate, make_user(factor=True, aal=None), "/invoices"))[0] == "/mfa/verify"


class TestForcedEnrolmentBounce:
  @pytest.fixture(autouse=True)
  def required(self, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "REQUIRE_MFA", "true")

  # No factor on the server-side user, single-factor token.
  USER = make_user(aal="aal1")

  async def test_preserves_the_destination_as_return_to(self, gate: Gate) -> None:
    path, params, _ = url_of(await run(gate, self.USER, "/invoices/new"))
    assert path == "/mfa/enroll"
    assert params["returnTo"] == "/invoices/new"

  async def test_steps_up_instead_of_enrolling_when_the_server_side_user_already_has_a_verified_factor(self, gate: Gate) -> None:
    assert url_of(await run(gate, make_user(factor=True, aal="aal1"), "/invoices/new"))[0] == "/mfa/verify"

  async def test_skips_enrolment_for_a_user_with_no_company_as_before(self, gate: Gate) -> None:
    gate.company = ResolvedCompany(None, None, degraded=False)
    assert (await run(gate, self.USER, "/select-company")).status == 200

  async def test_reads_the_factor_state_off_the_token_not_a_second_auth_call(self, gate: Gate) -> None:
    assert url_of(await run(gate, self.USER, "/invoices/new"))[0] == "/mfa/enroll"
    assert gate.idp_calls == 0

  async def test_lets_an_aal2_token_through_even_when_the_server_side_user_has_no_factor_left(self, gate: Gate) -> None:
    response = await run(gate, make_user(aal="aal2"), "/invoices/new")
    assert response.status == 200
    assert gate.idp_calls == 0

  async def test_does_not_spend_an_mfa_lookup_on_rsc_and_prefetch_requests_at_aal2_either(self, gate: Gate) -> None:
    user = make_user(aal="aal2")
    await run(gate, user, "/invoices", headers={"rsc": "1"})
    await run(gate, user, "/invoices", headers={"next-router-prefetch": "1", "rsc": "1"})
    assert gate.idp_calls == 0


# ── API branch: the MFA gate for web sessions ───────────────────────────────────────────────────────────────


class TestMfaEnrollPasswordGate:
  """Fortknox-only: /mfa/enroll is gated behind has-password, which Accounted read from a fresh getUser(). The
  token's app_metadata is the login-time copy, so a password set since (users.has_password) must count."""

  BANKID_ONLY = make_user(app_metadata={"bankid_linked": True, "has_password": False})

  async def test_bounces_a_bankid_only_user_to_set_a_password_first(self, gate: Gate) -> None:
    path, params, _ = url_of(await run(gate, self.BANKID_ONLY, "/mfa/enroll?returnTo=%2Finvoices"))
    assert path == "/account/set-password"
    assert params["returnTo"] == "/mfa/enroll?returnTo=%2Finvoices"

  async def test_lets_a_bankid_only_user_through_once_the_password_is_set_although_the_token_is_stale(self, gate: Gate) -> None:
    gate.password_set = True
    assert (await run(gate, self.BANKID_ONLY, "/mfa/enroll?returnTo=%2Finvoices")).status == 200

  async def test_an_email_user_whose_column_was_never_written_still_passes(self, gate: Gate) -> None:
    # users.has_password stays false for a signup that never went through POST /account/password.
    gate.password_set = False
    assert (await run(gate, SIGNED_IN, "/mfa/enroll")).status == 200

  async def test_a_failed_read_defers_to_the_token(self, gate: Gate) -> None:
    gate.password_set = None
    assert url_of(await run(gate, self.BANKID_ONLY, "/mfa/enroll"))[0] == "/account/set-password"
    assert (await run(gate, SIGNED_IN, "/mfa/enroll")).status == 200


class TestApiMfaGate:
  FORBIDDEN = {"error": "MFA-verifiering krävs."}
  USER = make_user(factor=True, aal="aal1")

  @pytest.fixture(autouse=True)
  def required(self, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "REQUIRE_MFA", "true")

  async def test_returns_403_for_an_aal1_session_whose_server_side_user_has_a_verified_factor(self, gate: Gate) -> None:
    response = await run(gate, self.USER, "/api/invoices")
    assert response.status == 403
    assert response.body == self.FORBIDDEN

  async def test_never_consults_a_client_view_of_the_assurance_level_or_a_second_factor_lookup(self, gate: Gate) -> None:
    assert (await run(gate, self.USER, "/api/invoices")).status == 403
    assert gate.idp_calls == 0

  async def test_lets_an_aal2_session_through(self, gate: Gate) -> None:
    assert (await run(gate, make_user(factor=True, aal="aal2"), "/api/invoices")).status == 200

  @pytest.mark.parametrize("failure", ["error", "throw"])
  async def test_fails_closed_when_the_assurance_level_cannot_be_read(self, gate: Gate, idp: InMemoryIdentityProvider, failure: str) -> None:
    # As in TestMfaStepUpBounce: the factor state of a claim-less token cannot be read, so the AAL1 call is refused.
    idp.fail["list_factors"] = IdentityError("upstream unavailable", status=503) if failure == "error" else OSError("network down")
    gate.real_factor_lookup = True
    with capture_logs() as logs:
      response = await run(gate, make_user(claim=False, aal="aal1"), "/api/invoices")
    assert response.status == 403
    assert response.body == {"error": "MFA-verifiering krävs."}
    assert len(idp.calls_to("list_factors")) == 1
    assert any(entry["log_level"] == "error" for entry in logs)

  async def test_fails_closed_when_the_verified_claims_carry_no_aal(self, gate: Gate) -> None:
    assert (await run(gate, make_user(factor=True, aal=None), "/api/invoices")).status == 403

  async def test_passes_a_user_with_nothing_to_step_up_to(self, gate: Gate) -> None:
    # Enrolment stays the page gate's job. An unverified factor is no factor: the claim reads False.
    assert (await run(gate, make_user(aal="aal1"), "/api/invoices")).status == 200
    assert (await run(gate, make_user(factor=False, aal="aal1"), "/api/invoices")).status == 200
    assert gate.idp_calls == 0

  async def test_keeps_the_aal1_escape_hatches_and_the_oauth_endpoints_open(self, gate: Gate) -> None:
    for path in ("/api/account/delete", "/api/company/current", "/api/mcp-oauth/token"):
      assert (await run(gate, self.USER, path)).status == 200

  async def test_keeps_the_aal1_session_routes_open_and_auth_me_only_for_reads(self, gate: Gate) -> None:
    for path in ("/api/auth/logout", "/api/auth/mfa/verify", "/api/auth/me"):
      assert (await run(gate, self.USER, path)).status == 200
    assert (await run(gate, self.USER, "/api/auth/logout", method="POST")).status == 200
    assert (await run(gate, self.USER, "/api/auth/me", method="HEAD")).status == 200
    # Accounted's /api/auth/me was a GET-only read; Fortknox's PATCH /v1/auth/me writes users.timezone.
    assert (await run(gate, self.USER, "/api/auth/me", method="PATCH")).status == 403

  async def test_skips_bearer_auth_surfaces_by_path_and_only_with_the_header_present(self, gate: Gate) -> None:
    headers = {"authorization": "Bearer key"}
    assert (await run(gate, self.USER, "/api/v1/companies/c1/invoices", headers=headers)).status == 200
    assert (await run(gate, self.USER, "/api/extensions/ext/mcp-server/mcp", headers=headers)).status == 200
    # A web session on a v1 path without the header is still a web session.
    assert (await run(gate, self.USER, "/api/v1/companies/c1/invoices")).status == 403
    # A forged header on a session-authenticated route never disables the gate.
    assert (await run(gate, self.USER, "/api/invoices", headers=headers)).status == 403

  async def test_does_not_gate_bankid_linked_users(self, gate: Gate) -> None:
    user = make_user(factor=True, aal="aal1", app_metadata={"bankid_linked": True})
    assert (await run(gate, user, "/api/invoices")).status == 200

  async def test_still_gates_an_enrolled_user_when_mfa_is_not_required_and_lets_a_factor_less_one_through(self, gate: Gate, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "REQUIRE_MFA", "true\n")
    assert (await run(gate, self.USER, "/api/invoices")).status == 403
    env.setattr(settings, "REQUIRE_MFA", "")
    assert (await run(gate, self.USER, "/api/invoices")).status == 403
    assert (await run(gate, make_user(aal="aal1"), "/api/invoices")).status == 200


# ── No-company branch: the byrå cockpit exception ───────────────────────────────────────────────────────────


class TestByraMembersWithZeroCompanies:
  @pytest.fixture(autouse=True)
  def no_company(self, gate: Gate) -> None:
    gate.company = ResolvedCompany(None, "sv", degraded=False)

  async def test_steers_a_byra_owner_from_the_dashboard_root_to_the_empty_cockpit_not_onboarding(self, gate: Gate) -> None:
    gate.byra_roles = ["owner"]
    assert url_of(await run(gate, SIGNED_IN, "/"))[0] == "/byra"

  async def test_lets_a_byra_admin_through_to_cockpit_routes(self, gate: Gate) -> None:
    gate.byra_roles = ["admin"]
    for path in ("/byra", "/clients", "/companies/new-client", "/settings/brand"):
      assert (await run(gate, SIGNED_IN, path)).status == 200

  async def test_steers_a_plain_byra_member_to_the_cockpit_too(self, gate: Gate) -> None:
    gate.byra_roles = ["member"]
    assert url_of(await run(gate, SIGNED_IN, "/"))[0] == "/byra"

  async def test_keeps_the_onboarding_redirect_for_non_byra_users(self, gate: Gate) -> None:
    assert url_of(await run(gate, SIGNED_IN, "/"))[0] == "/onboarding"


# ── Home-domain affinity (WL): the domain corrects itself ──────────────────────────────────────────────────


BRAND_B = "https://brand-b.accounted.se"
BRAND_A = "https://brand-a.accounted.se"
PLATFORM = "https://app.gnubok.se"


def home_ok(response: ProxyResponse) -> str | None:
  cookie = response.cookie("gnubok-home-ok")
  return cookie.value if cookie else None


class TestHomeDomainAffinity:
  async def test_redirects_a_byra_member_on_a_foreign_byra_domain_to_their_own_domain(self, gate: Gate) -> None:
    gate.byra_domains = ["brand-a.accounted.se"]
    assert (await run(gate, SIGNED_IN, "/", origin=BRAND_B)).location == f"{BRAND_A}/"

  async def test_redirects_a_byra_member_on_the_platform_domain_to_their_byra_domain(self, gate: Gate) -> None:
    gate.byra_domains = ["brand-b.accounted.se"]
    assert (await run(gate, SIGNED_IN, "/", origin=PLATFORM)).location == f"{BRAND_B}/"

  async def test_preserves_path_and_query_across_the_affinity_redirect(self, gate: Gate) -> None:
    gate.byra_domains = ["brand-b.accounted.se"]
    assert (await run(gate, SIGNED_IN, "/invoices/abc?tab=payments", origin=PLATFORM)).location == f"{BRAND_B}/invoices/abc?tab=payments"

  async def test_lets_a_byra_member_through_on_their_own_domain_and_caches_the_verdict(self, gate: Gate) -> None:
    gate.byra_domains = ["brand-b.accounted.se"]
    response = await run(gate, SIGNED_IN, "/byra", origin=BRAND_B)
    assert response.status == 200
    assert home_ok(response) == "user-1~brand-b.accounted.se"

  async def test_keeps_a_byra_member_with_a_brandless_personal_company_on_the_canonical_host(self, gate: Gate) -> None:
    gate.byra_domains = ["brand-b.accounted.se"]
    gate.canonical_company = True  # a personal company with no team at all
    response = await run(gate, SIGNED_IN, "/", origin=PLATFORM)
    assert response.status == 200
    assert response.location is None
    assert home_ok(response) == "user-1~app.gnubok.se"

  async def test_counts_a_company_whose_team_has_no_brand_as_canonical_homed_too(self, gate: Gate) -> None:
    # The DB lookup's predicate (no team, or a team without a brands row) is tested in test_session_gate_db.py.
    gate.byra_domains = ["brand-b.accounted.se"]
    gate.canonical_company = True
    response = await run(gate, SIGNED_IN, "/", origin=PLATFORM)
    assert response.status == 200
    assert home_ok(response) == "user-1~app.gnubok.se"

  async def test_still_redirects_a_byra_member_whose_companies_are_all_brand_homed(self, gate: Gate) -> None:
    gate.byra_domains = ["brand-b.accounted.se"]
    gate.canonical_company = False
    assert (await run(gate, SIGNED_IN, "/", origin=PLATFORM)).location == f"{BRAND_B}/"

  async def test_still_redirects_off_a_foreign_byra_domain_even_with_a_canonical_personal_company(self, gate: Gate) -> None:
    gate.byra_domains = ["brand-a.accounted.se"]
    gate.canonical_company = True
    assert (await run(gate, SIGNED_IN, "/", origin=BRAND_B)).location == f"{BRAND_A}/"

  async def test_stays_put_without_caching_when_the_canonical_company_lookup_fails(self, gate: Gate) -> None:
    gate.byra_domains = ["brand-b.accounted.se"]
    gate.canonical_company = None
    with capture_logs() as logs:
      response = await run(gate, SIGNED_IN, "/", origin=PLATFORM)
    # Fail open: no redirect, and no home-ok cookie so the next request re-runs the check.
    assert response.status == 200
    assert home_ok(response) is None
    assert any(entry["log_level"] == "error" for entry in logs)

  async def test_tolerates_the_array_shape_for_the_embedded_brand(self, gate: Gate) -> None:
    # PostgREST returned the brand embed as an object or an array; the SQL lookup returns the domains flat.
    gate.byra_domains = ["brand-a.accounted.se"]
    assert (await run(gate, SIGNED_IN, "/", origin=BRAND_B)).location == f"{BRAND_A}/"

  async def test_redirects_a_user_with_no_byra_ties_off_a_brand_domain_to_the_platform(self, gate: Gate) -> None:
    gate.host_brand = HostBrand(id="brand-host", team_id="team-brand-b")
    assert (await run(gate, SIGNED_IN, "/", origin=BRAND_B)).location == f"{PLATFORM}/"

  async def test_keeps_an_allowlisted_email_on_the_brand_domain_before_any_membership_exists(self, gate: Gate) -> None:
    gate.host_brand = HostBrand(id="brand-b-id", team_id="team-brand-b")
    gate.allowlisted = True
    response = await run(gate, make_user(email="owner@partner.example"), "/", origin=BRAND_B)
    assert response.status == 200
    assert response.location is None
    assert home_ok(response) == "user-1~brand-b.accounted.se"
    assert gate.allowlist_calls == [("brand-b-id", "owner@partner.example")]

  async def test_still_redirects_a_non_allowlisted_email_off_the_brand_domain(self, gate: Gate) -> None:
    gate.host_brand = HostBrand(id="brand-b-id", team_id="team-brand-b")
    gate.allowlisted = False
    assert (await run(gate, make_user(email="stranger@example.com"), "/", origin=BRAND_B)).location == f"{PLATFORM}/"

  async def test_skips_the_allowlist_lookup_for_a_user_without_an_email(self, gate: Gate) -> None:
    gate.host_brand = HostBrand(id="brand-host", team_id="team-brand-b")
    gate.allowlisted = True
    assert (await run(gate, SIGNED_IN, "/", origin=BRAND_B)).location == f"{PLATFORM}/"
    assert gate.allowlist_calls == []

  async def test_keeps_a_byra_client_user_on_the_byra_domain_their_company_lives_under(self, gate: Gate) -> None:
    gate.host_brand = HostBrand(id="brand-host", team_id="team-brand-b")
    gate.client_company = True
    assert (await run(gate, SIGNED_IN, "/", origin=BRAND_B)).status == 200

  async def test_does_nothing_on_the_platform_domain_for_regular_users(self, gate: Gate) -> None:
    assert (await run(gate, SIGNED_IN, "/", origin=PLATFORM)).status == 200

  async def test_does_nothing_on_localhost_and_direct_vercel_hosts(self, gate: Gate) -> None:
    gate.byra_domains = ["brand-b.accounted.se"]
    for origin in (ORIGIN, "https://erp-base-abc123.vercel.app"):
      assert (await run(gate, SIGNED_IN, "/byra", origin=origin)).status == 200

  async def test_skips_the_check_while_this_users_ok_cookie_for_this_host_is_fresh(self, gate: Gate) -> None:
    gate.byra_domains = ["brand-a.accounted.se"]
    response = await run(gate, SIGNED_IN, "/", origin=BRAND_B, cookies={"gnubok-home-ok": "user-1~brand-b.accounted.se"})
    assert response.status == 200

  async def test_ignores_an_ok_cookie_left_behind_by_a_different_user_and_still_bounces(self, gate: Gate) -> None:
    gate.host_brand = HostBrand(id="brand-b-id", team_id="team-brand-b")
    response = await run(gate, SIGNED_IN, "/", origin=BRAND_B, cookies={"gnubok-home-ok": "user-OTHER~brand-b.accounted.se"})
    assert response.location == f"{PLATFORM}/"

  async def test_ignores_a_stale_host_only_cookie_from_the_pre_user_scoped_format(self, gate: Gate) -> None:
    gate.host_brand = HostBrand(id="brand-b-id", team_id="team-brand-b")
    response = await run(gate, SIGNED_IN, "/", origin=BRAND_B, cookies={"gnubok-home-ok": "brand-b.accounted.se"})
    assert response.location == f"{PLATFORM}/"


# ── per-request timing header and log line ──────────────────────────────────────────────────────────────────


def last_log(logs: list[dict[str, Any]]) -> dict[str, Any]:
  completed = [entry for entry in logs if entry.get("event") == "proxy completed"]
  assert len(completed) == 1
  return completed[0]


class TestTimingHeaderAndLogLine:
  # The gate only logs an /api call that brings a web session: Accounted's session cookie, Fortknox's web bearer.
  async def test_page_responses_carry_server_timing_and_log_kind_page_with_the_route(self, gate: Gate) -> None:
    import re

    with capture_logs() as logs:
      response = await run(gate, SIGNED_IN, "/invoices")
    assert response.status == 200
    assert re.match(TIMING_RE, response.headers["Server-Timing"])
    assert "X-Proxy-Timing" not in response.headers
    ctx = last_log(logs)
    assert (ctx["kind"], ctx["route"], ctx["status"]) == ("page", "/invoices", 200)
    assert all(isinstance(ctx[k], int) for k in ("totalMs", "authMs", "companyMs"))

  async def test_classifies_prefetch_and_rsc_requests_from_the_app_router_headers(self, gate: Gate) -> None:
    with capture_logs() as logs:
      await run(gate, SIGNED_IN, "/invoices", headers={"next-router-prefetch": "1", "rsc": "1"})
    assert last_log(logs)["kind"] == "prefetch"
    with capture_logs() as logs:
      await run(gate, SIGNED_IN, "/invoices", headers={"rsc": "1"})
    assert last_log(logs)["kind"] == "rsc"

  async def test_api_responses_use_x_proxy_timing_and_leave_server_timing_to_the_route_wrapper(self, gate: Gate) -> None:
    import re

    with capture_logs() as logs:
      response = await run(gate, SIGNED_IN, "/api/settings", headers=SESSION_HEADER)
    assert re.match(TIMING_RE, response.headers["X-Proxy-Timing"])
    assert "Server-Timing" not in response.headers
    assert last_log(logs)["kind"] == "api"

  async def test_redirect_responses_also_carry_the_header_and_log_their_status(self, gate: Gate) -> None:
    import re

    with capture_logs() as logs:
      response = await run(gate, None, "/invoices")
    assert response.status == 307
    assert re.match(TIMING_RE, response.headers["Server-Timing"])
    assert last_log(logs)["status"] == 307

  async def test_production_keeps_the_numbers_in_the_log_line_but_sends_no_timing_header(self, gate: Gate, env: pytest.MonkeyPatch) -> None:
    # Accounted's Vercel production (VERCEL_ENV=production): Fortknox's FORTKNOX_ENV=production.
    env.setattr(settings, "ENV", Environment.production)
    with capture_logs() as logs:
      page = await run(gate, SIGNED_IN, "/invoices")
    assert page.status == 200
    assert "Server-Timing" not in page.headers and "X-Proxy-Timing" not in page.headers
    ctx = last_log(logs)
    assert ctx["kind"] == "page"
    assert all(isinstance(ctx[k], int) for k in ("totalMs", "authMs", "companyMs"))
    with capture_logs() as logs:
      api = await run(gate, SIGNED_IN, "/api/settings", headers=SESSION_HEADER)
    assert "Server-Timing" not in api.headers and "X-Proxy-Timing" not in api.headers
    assert last_log(logs)["kind"] == "api"

  async def test_a_self_hosted_production_server_sends_no_timing_header_either(self, gate: Gate, env: pytest.MonkeyPatch) -> None:
    # Accounted's NODE_ENV=production without VERCEL_ENV: Fortknox has the one FORTKNOX_ENV.
    env.setattr(settings, "ENV", Environment.production)
    with capture_logs() as logs:
      response = await run(gate, None, "/invoices")
    assert response.status == 307
    assert "Server-Timing" not in response.headers
    assert last_log(logs)["status"] == 307

  async def test_expose_timing_headers_true_brings_the_header_back_in_production(self, gate: Gate, env: pytest.MonkeyPatch) -> None:
    import re

    env.setattr(settings, "ENV", Environment.production)
    env.setattr(settings, "EXPOSE_TIMING_HEADERS", "true")
    response = await run(gate, SIGNED_IN, "/invoices")
    assert re.match(TIMING_RE, response.headers["Server-Timing"])

  async def test_never_logs_a_token_carrying_path_or_a_raw_entity_id(self, gate: Gate) -> None:
    with capture_logs() as logs:
      response = await run(gate, None, "/invite/9f8e7d6c5b4a3928171605f4e3d2c1b0")
    assert response.status == 200
    assert last_log(logs)["route"] == "/invite/*"
    with capture_logs() as logs:
      await run(gate, SIGNED_IN, "/invoices/6f1c2a3e-1234-4bcd-9abc-0123456789ab")
    assert last_log(logs)["route"] == "/invoices/:id"


# ── MFA-disabled and self-hosted paths ──────────────────────────────────────────────────────────────────────


class TestMfaDisabledAndSelfHosted:
  async def test_steps_up_an_enrolled_user_even_when_require_mfa_is_unset(self, gate: Gate) -> None:
    assert url_of(await run(gate, make_user(factor=True, aal="aal1"), "/settings/tax"))[0] == "/mfa/verify"

  async def test_does_not_force_enrolment_when_require_mfa_is_unset(self, gate: Gate) -> None:
    assert (await run(gate, make_user(aal="aal1"), "/settings/tax")).status == 200

  async def test_does_not_force_enrolment_under_the_unreadable_production_value(self, gate: Gate, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "REQUIRE_MFA", "true\n")
    assert (await run(gate, make_user(aal="aal1"), "/settings/tax")).status == 200

  async def test_does_not_redirect_on_self_hosted_even_with_mfa_required(self, gate: Gate, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "REQUIRE_MFA", "true")
    env.setattr(settings, "SELF_HOSTED", "true")
    assert (await run(gate, make_user(factor=True, aal="aal1"), "/settings/tax")).status == 200

  async def test_does_not_redirect_bankid_linked_users_who_are_already_2fa(self, gate: Gate, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "REQUIRE_MFA", "true")
    user = make_user(factor=True, aal="aal1", app_metadata={"bankid_linked": True})
    assert (await run(gate, user, "/settings/tax")).status == 200


# ── f55bc8614 (auth.delta.03) ────────────────────────────────────────────────────────────────────────────────


class TestAnonymousAccessToTheLegalDocuments:
  @pytest.mark.parametrize("path", ["/terms", "/privacy", "/dpa", "/subprocessors"])
  async def test_serves_the_document_without_a_login_bounce(self, gate: Gate, path: str) -> None:
    response = await run(gate, None, path)
    assert response.status != 307
    assert response.location is None

  async def test_keeps_an_unlisted_path_under_a_legal_prefix_protected(self, gate: Gate) -> None:
    response = await run(gate, None, "/privacy-settings")
    assert response.status == 307
    assert url_of(response)[0] == "/login"


class TestAnonymousAccessToAReminderAnswerLink:
  async def test_serves_the_link_without_a_login_bounce(self, gate: Gate) -> None:
    response = await run(gate, None, "/invoice-action/0f3a9c")
    assert response.status != 307
    assert response.location is None

  async def test_serves_it_to_a_signed_in_user_without_redirecting_away(self, gate: Gate) -> None:
    assert (await run(gate, SIGNED_IN, "/invoice-action/0f3a9c")).status != 307

  async def test_keeps_the_bare_prefix_protected(self, gate: Gate) -> None:
    response = await run(gate, None, "/invoice-actions")
    assert response.status == 307
    assert url_of(response)[0] == "/login"


class TestASessionTheBrowserBroughtThatHasEnded:
  """Accounted read the session cookie (`sb-<ref>-auth-token`, or its `.N` chunks); Fortknox's is the web app's bearer
  on the gate request. A bearer the token check refused reaches the gate as no user."""

  async def test_is_named_on_login_and_the_way_back_is_still_remembered(self, gate: Gate) -> None:
    response = await run(gate, None, "/settings/tax?tab=moms", headers={"authorization": "Bearer dead"})
    assert response.location == f"{ORIGIN}/login?next=%2Fsettings%2Ftax%3Ftab%3Dmoms&reason=ended"

  async def test_is_named_on_the_root_page_too(self, gate: Gate) -> None:
    response = await run(gate, None, "/", headers={"Authorization": "Bearer dead"})
    assert response.location == f"{ORIGIN}/login?reason=ended"

  async def test_is_not_claimed_for_a_browser_that_brought_no_session(self, gate: Gate) -> None:
    plain = await run(gate, None, "/settings/tax")
    other_cookies = await run(gate, None, "/settings/tax", cookies={"gnubok-locale": "sv", "sb-test-auth-token": "x"})
    assert plain.location == f"{ORIGIN}/login?next=%2Fsettings%2Ftax"
    assert other_cookies.location == f"{ORIGIN}/login?next=%2Fsettings%2Ftax"


class TestPublicApiEndpointsThatNeverReadTheSession:
  async def test_get_no_lookups_and_no_cookie_writes(self, gate: Gate) -> None:
    for path in ["/api/version", "/api/health", "/api/log"]:
      gate.calls.clear()
      response = await run(gate, SIGNED_IN, path, headers=SESSION_HEADER, cookies={"gnubok-auth-method": "bankid"})
      assert response.status == 200, path
      assert gate.calls == [], path
      assert response.cookies == [], path

  async def test_keeps_the_full_session_handling_on_every_other_api_path_look_alikes_included(self, gate: Gate, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "SESSION_TIMEOUT_FORCE_ALL", "true")
    for path in ["/api/versions", "/api/version/history", "/api/health-report", "/api/auth/heartbeat"]:
      gate.calls.clear()
      await run(gate, SIGNED_IN, path, headers=SESSION_HEADER)
      assert "get_session_state" in gate.calls, path


class TestAUserWhoDeletedTheirLastCompany:
  @pytest.fixture
  def no_company(self, gate: Gate) -> Gate:
    gate.company = ResolvedCompany(None, "sv", degraded=False)
    return gate

  async def test_reaches_the_delete_account_page_and_profil_instead_of_onboarding(self, no_company: Gate) -> None:
    # Deleting the account requires owning no companies, so this user is company-less by construction.
    for path in [ACCOUNT_DELETION_PATH, "/settings/account"]:
      response = await run(no_company, SIGNED_IN, path)
      assert response.status == 200, path
      assert response.location is None, path

  async def test_still_sends_company_pages_to_onboarding(self, no_company: Gate) -> None:
    assert url_of(await run(no_company, SIGNED_IN, "/settings/company"))[0] == "/onboarding"


class TestLandingAfterABankIdLogin:
  @pytest.fixture
  def bankid(self, gate: Gate) -> Gate:
    gate.bankid_enrichment = True
    return gate

  async def test_sends_a_user_without_a_company_on_to_the_bankid_picker(self, bankid: Gate) -> None:
    bankid.company = ResolvedCompany(None, "sv", degraded=False)
    assert url_of(await run(bankid, SIGNED_IN, "/"))[0] == "/select-company"

  async def test_opens_the_active_company_for_a_user_who_has_one_whatever_the_bankid_roles_say(self, bankid: Gate) -> None:
    response = await run(bankid, SIGNED_IN, "/")
    assert response.status == 200
    assert response.location is None


class TestSessionlessApiLogLine:
  async def test_writes_no_line_for_a_sessionless_api_call_a_bearer_mcp_call_still_sends_the_header(self, gate: Gate) -> None:
    import re

    with capture_logs() as logs:
      response = await run(gate, None, "/api/extensions/ext/mcp-server/mcp", method="POST", headers={"authorization": "Bearer gnubok_sk_test"})
    assert re.match(TIMING_RE, response.headers["X-Proxy-Timing"])
    assert [entry for entry in logs if entry.get("event") == "proxy completed"] == []


class TestServerHeldCookieAttributes:
  """CASA 2.3.1/2.3.2. The Supabase session cookie's own options, its Secure-over-https case, the legacy rewrite and the
  GoTrue fetch have no counterpart (no Supabase cookie session); the gate's other cookies follow cookie_options."""

  async def test_writes_every_other_proxy_cookie_http_only_company_hint_locale_keeps_script_access(self, gate: Gate) -> None:
    response = await run(gate, SIGNED_IN, "/settings/tax", cookies={"gnubok-locale": "en"})
    company = response.cookie("gnubok-company-id")
    locale = response.cookie("gnubok-locale")
    assert company is not None and company.http_only is True and company.same_site == "lax"
    # The web app reads the locale cookie from document.cookie (DECISIONS 2026-12-05, auth.delta.02).
    assert locale is not None and locale.http_only is False and locale.same_site == "lax"
    assert company.secure is False and locale.secure is False

  async def test_marks_them_secure_when_the_request_arrived_over_https(self, gate: Gate) -> None:
    forwarded = await run(
      gate, SIGNED_IN, "/settings/tax", cookies={"gnubok-locale": "en", "gnubok-company-id": "gone"}, headers={"x-forwarded-proto": "https"}
    )
    direct = await run(gate, SIGNED_IN, "/settings/tax", cookies={"gnubok-locale": "en"}, origin="https://app.fortknox.example")
    for response in (forwarded, direct):
      assert [c.secure for c in response.cookies] == [True] * len(response.cookies)
      assert len(response.cookies) >= 2
    company = forwarded.cookie("gnubok-company-id")
    assert company is not None and company.value == "company-1" and company.http_only is True
