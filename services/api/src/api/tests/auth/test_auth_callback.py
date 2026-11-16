"""Accounted's src/app/(auth)/auth/callback/__tests__/{route,bankid-pending,email-change-status,email-change-stock-links}
.test.ts against POST /auth/callback, over the real app and database.

The TS drove the GoTrue route with a mocked SSR client: verifyOtp / exchangeCodeForSession succeeding or failing,
getUser, the AAL levels, and the service client's bankid_identities / company tables. In Fortknox the web page
completes Auth0's redirect and posts the callback's query here (DECISIONS 2026-11-16), so:

- a successful exchange or verified link is a request with the verified token (the test user), a rejected one a
  request without it;
- the AAL levels are the token's amr plus has_verified_factor;
- the location is the `redirect` the web page navigates to (same origin), the cookies `set_cookies` /
  `delete_cookies`;
- the bankid_identities rows, memberships and teams are real rows; GoTrue's admin user is the in-memory identity
  provider; tenancy's landing and byrå-team acceptance are the doubles the TS mocked;
- the email-change links are the API's own DB-held change (two tokens on the users row).
"""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
from api.auth import callback as callback_module
from api.auth.identity import Identity, InMemoryIdentityProvider
from api.auth.schemas import UserInfo
from api.common.route_context import request_user
from api.companies.service import TeamInviteAcceptOutcome
from api.models.user import User
from api.tests.auth.mail_doubles import Claims
from api.tests.auth.tenancy_doubles import Tenancy
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SUB = "auth0|test-user"
EMAIL = "typed@example.com"
CONSENT = "/api/mcp-oauth/authorize?response_type=code&state=xyz"


@pytest_asyncio.fixture
async def as_user(app: FastAPI) -> Any:
  previous = app.dependency_overrides[request_user]

  def use(info: UserInfo | None) -> None:
    app.dependency_overrides[request_user] = lambda: info

  yield use
  app.dependency_overrides[request_user] = previous


@pytest.fixture(autouse=True)
def env(idp: InMemoryIdentityProvider, tenancy: Tenancy, hosted: Any, claims: Claims) -> Tenancy:
  return tenancy


def signed_in(as_user: Any, **overrides: Any) -> UserInfo:
  info = UserInfo(**{"sub": SUB, "email": EMAIL, **overrides})
  as_user(info)
  return info


def signed_out(as_user: Any) -> None:
  as_user(None)


async def callback(client: httpx.AsyncClient, **query: str) -> dict[str, Any]:
  res = await client.post("/auth/callback", json=query)
  assert res.status_code == 200, res.text
  return res.json()


def location(answer: dict[str, Any]) -> str:
  return answer["redirect"]


async def with_team(session: AsyncSession, user: User) -> None:
  """The SSR client of clientWithTeamMembership(): the user already has a team."""
  team_id = (await session.execute(text("INSERT INTO teams (name, created_by) VALUES ('Personal', :u) RETURNING id"), {"u": user.id})).scalar_one()
  await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": team_id, "u": user.id})


class TestRecoveryFlow:
  async def test_redirects_to_reset_password_after_a_successful_recovery_link(self, client: httpx.AsyncClient, as_user: Any, user: User) -> None:
    signed_in(as_user)
    assert location(await callback(client, token_hash="abc", type="recovery", next="/reset-password")) == "/reset-password"

  async def test_redirects_to_reset_password_after_a_successful_code_exchange_when_next_is_reset_password(
    self, client: httpx.AsyncClient, as_user: Any, user: User
  ) -> None:
    signed_in(as_user)
    assert location(await callback(client, code="xyz", next="/reset-password")) == "/reset-password"

  async def test_tags_a_failed_recovery_link_with_flow_recovery(self, client: httpx.AsyncClient, as_user: Any) -> None:
    signed_out(as_user)
    assert location(await callback(client, token_hash="expired", type="recovery", next="/reset-password")) == "/login?error=auth_error&flow=recovery"

  async def test_tags_a_failed_signup_confirmation_with_flow_signup(self, client: httpx.AsyncClient, as_user: Any) -> None:
    signed_out(as_user)
    assert location(await callback(client, code="xyz")) == "/login?error=auth_error&flow=signup"

  async def test_tags_a_failed_oauth_code_exchange_with_flow_oauth(self, client: httpx.AsyncClient, as_user: Any) -> None:
    signed_out(as_user)
    assert location(await callback(client, code="xyz", flow="oauth")) == "/login?error=auth_error&flow=oauth"

  async def test_tags_a_provider_denial_with_flow_oauth(self, client: httpx.AsyncClient, as_user: Any) -> None:
    signed_out(as_user)
    assert location(await callback(client, flow="oauth", error="access_denied")) == "/login?error=auth_error&flow=oauth"


class TestAdminInvite:
  async def test_routes_a_verified_invite_to_reset_password_and_preserves_the_invite_token_from_next(
    self, client: httpx.AsyncClient, as_user: Any, user: User
  ) -> None:
    signed_in(as_user)
    answer = await callback(client, token_hash="abc", type="invite", next="/invite/gnubok_inv_tok123")
    assert location(answer) == "/reset-password"
    [cookie] = answer["set_cookies"]
    assert (cookie["name"], cookie["value"], cookie["path"], cookie["http_only"], cookie["same_site"], cookie["max_age"]) == (
      "gnubok-invite-token",
      "gnubok_inv_tok123",
      "/",
      False,
      "lax",
      7 * 24 * 60 * 60,
    )

  async def test_routes_a_verified_invite_without_an_invite_path_in_next_without_the_cookie(self, client: httpx.AsyncClient, as_user: Any, user: User) -> None:
    signed_in(as_user)
    answer = await callback(client, token_hash="abc", type="invite")
    assert location(answer) == "/reset-password"
    assert answer["set_cookies"] == []


class TestMcpOAuthResume:
  async def test_sends_a_confirmed_signup_back_to_the_consent_page_when_next_targets_it(
    self, client: httpx.AsyncClient, as_user: Any, user: User, session: AsyncSession
  ) -> None:
    await with_team(session, user)
    signed_in(as_user)
    assert location(await callback(client, token_hash="abc", type="signup", next=CONSENT)) == CONSENT

  async def test_carries_the_consent_destination_through_the_mfa_verify_step(
    self, client: httpx.AsyncClient, as_user: Any, user: User, session: AsyncSession
  ) -> None:
    await with_team(session, user)
    signed_in(as_user, has_verified_factor=True)
    parts = urlsplit(location(await callback(client, token_hash="abc", type="signup", next=CONSENT)))
    assert parts.path == "/mfa/verify"
    assert parse_qs(parts.query)["returnTo"] == [CONSENT]

  async def test_still_lands_on_the_dashboard_for_any_other_next(self, client: httpx.AsyncClient, as_user: Any, user: User, session: AsyncSession) -> None:
    await with_team(session, user)
    signed_in(as_user)
    assert location(await callback(client, token_hash="abc", type="signup", next="/settings")) == "/"

  async def test_ignores_an_off_origin_next_that_merely_contains_the_consent_path(
    self, client: httpx.AsyncClient, as_user: Any, user: User, session: AsyncSession
  ) -> None:
    await with_team(session, user)
    signed_in(as_user)
    assert location(await callback(client, token_hash="abc", type="signup", next="https://evil.example" + CONSENT)) == "/"


class TestCockpitLanding:
  async def test_lands_byra_staff_in_the_cockpit_when_the_helper_resolves_clients(
    self, client: httpx.AsyncClient, as_user: Any, user: User, session: AsyncSession, tenancy: Tenancy
  ) -> None:
    await with_team(session, user)
    tenancy.landing = "/clients"
    signed_in(as_user)
    assert location(await callback(client, token_hash="abc", type="magiclink", host="app.brand-f.se")) == "/clients"
    assert tenancy.landing_calls == [(user.id, "app.brand-f.se")]

  async def test_degrades_to_the_dashboard_when_the_helper_throws(self, client: httpx.AsyncClient, as_user: Any, user: User, tenancy: Tenancy) -> None:
    tenancy.landing = RuntimeError("brands unavailable")
    signed_in(as_user)
    assert location(await callback(client, token_hash="abc", type="magiclink")) == "/"

  async def test_never_consults_the_helper_when_next_resumes_the_mcp_oauth_consent_flow(
    self, client: httpx.AsyncClient, as_user: Any, user: User, tenancy: Tenancy
  ) -> None:
    signed_in(as_user)
    assert location(await callback(client, token_hash="abc", type="signup", next=CONSENT)) == CONSENT
    assert tenancy.landing_calls == []


class TestTeamInvite:
  async def test_accepts_a_byra_team_invite_from_the_cookie_lands_in_clients_and_clears_the_cookie(
    self, client: httpx.AsyncClient, as_user: Any, user: User, tenancy: Tenancy
  ) -> None:
    tenancy.team_invite = TeamInviteAcceptOutcome(status="accepted", team_id="team-1", team_name="Byrån")
    tenancy.landing = "/clients"
    signed_in(as_user, email=None)
    answer = await callback(client, token_hash="abc", type="signup", invite_token="gnubok_inv_team", host="app.brand-f.se")
    assert tenancy.team_invite_calls == [(user.id, user.email, "gnubok_inv_team")]
    assert location(answer) == "/clients"
    assert answer["delete_cookies"] == ["gnubok-invite-token"]

  async def test_keeps_the_cookie_for_the_onboarding_retry_when_the_team_invite_is_not_accepted(
    self, client: httpx.AsyncClient, as_user: Any, user: User, tenancy: Tenancy
  ) -> None:
    signed_in(as_user)
    answer = await callback(client, token_hash="abc", type="signup", invite_token="gnubok_inv_team")
    assert "gnubok-invite-token" not in answer["delete_cookies"]


class TestOffOriginNext:
  async def test_never_redirects_off_origin_after_a_successful_exchange(self, client: httpx.AsyncClient, as_user: Any, user: User, tenancy: Tenancy) -> None:
    # The landing helper answering nothing useful must not let the raw `next` through.
    tenancy.landing = RuntimeError("no user")
    signed_in(as_user)
    redirect = location(await callback(client, code="xyz", next="//evil.example.com/steal"))
    assert redirect.startswith("/") and not redirect.startswith("//")


# --- Pending BankID identities ---------------------------------------------------------------------------------


async def pending_identity(session: AsyncSession, user: User) -> None:
  await session.execute(
    text("INSERT INTO bankid_identities (user_id, personal_number_hash, personal_number_enc) VALUES (:u, 'hash', '\\x00')"),
    {"u": user.id},
  )


async def verified_at(session: AsyncSession, user: User) -> list[datetime | None]:
  return list((await session.execute(text("SELECT email_verified_at FROM bankid_identities WHERE user_id = :u"), {"u": user.id})).scalars())


PENDING_METADATA = {"bankid_pending": True, "has_password": False}


@pytest_asyncio.fixture
async def pending_user(as_user: Any, user: User, session: AsyncSession, idp: InMemoryIdentityProvider) -> User:
  """A BankID signup whose holder has followed the confirmation mail: Auth0 holds the address as verified, and the
  token (minted at the next sign-in) still carries bankid_pending."""
  await pending_identity(session, user)
  idp.add_user(SUB, EMAIL, email_verified=True, app_metadata=dict(PENDING_METADATA), identities=[Identity(provider="email", user_id=SUB, email=EMAIL)])
  signed_in(as_user, app_metadata=dict(PENDING_METADATA))
  return user


class TestPendingBankId:
  """bankid-pending.test.ts. The TS's verified confirmation link (verifyOtp, which signed the clicker in) is, under
  Auth0, the sign-in that follows the provider's verification: a plain code callback with the address verified at the
  provider. A password reset is Auth0's, which stamps last_password_reset (DECISIONS 2026-11-16)."""

  async def test_promotes_the_identity_when_the_bankid_holder_clicks_the_confirmation_mail(
    self, client: httpx.AsyncClient, pending_user: User, session: AsyncSession, idp: InMemoryIdentityProvider
  ) -> None:
    assert location(await callback(client, code="xyz")) == "/"
    [stamp] = await verified_at(session, pending_user)
    assert stamp is not None
    assert idp.calls_to("update_user") == [(SUB, {"app_metadata": {"has_password": False, "bankid_linked": True, "bankid_pending": None}})]

  async def test_does_nothing_for_a_confirmation_without_the_bankid_pending_flag(
    self, client: httpx.AsyncClient, as_user: Any, user: User, session: AsyncSession, idp: InMemoryIdentityProvider
  ) -> None:
    await pending_identity(session, user)
    idp.add_user(SUB, EMAIL, email_verified=True)
    signed_in(as_user, app_metadata={"provider": "email"})
    await callback(client, code="xyz")
    assert await verified_at(session, user) == [None]
    assert idp.calls_to("get_user") == []
    assert idp.calls_to("update_user") == []

  async def test_does_nothing_when_the_link_was_rejected(
    self, client: httpx.AsyncClient, pending_user: User, as_user: Any, session: AsyncSession, idp: InMemoryIdentityProvider
  ) -> None:
    signed_out(as_user)
    assert location(await callback(client, code="xyz")) == "/login?error=auth_error&flow=signup"
    assert await verified_at(session, pending_user) == [None]
    assert idp.calls_to("update_user") == []

  async def test_revokes_instead_of_promoting_when_the_link_is_a_password_reset(
    self, client: httpx.AsyncClient, pending_user: User, session: AsyncSession, idp: InMemoryIdentityProvider
  ) -> None:
    # The real owner reset the password through Auth0's ticket (which also verified the address), then signed in.
    idp.users[SUB].last_password_reset = "2026-11-16T09:00:00.000Z"
    assert location(await callback(client, code="xyz")) == "/"
    assert await verified_at(session, pending_user) == []
    # Then the reset's password is adopted (TestPasswordResetAdoption): has_password flips as POST /account/password did.
    assert idp.calls_to("update_user") == [
      (SUB, {"app_metadata": {"has_password": False, "bankid_pending": None}}),
      (SUB, {"app_metadata": {"has_password": True, "bankid_pending": None}}),
    ]
    assert "bankid_linked" not in idp.users[SUB].app_metadata

  async def test_revokes_when_the_account_already_carries_a_google_identity(
    self, client: httpx.AsyncClient, pending_user: User, session: AsyncSession, idp: InMemoryIdentityProvider
  ) -> None:
    idp.users[SUB].identities.append(Identity(provider="google-oauth2", user_id="g-1", email=EMAIL))
    await callback(client, code="xyz")
    assert await verified_at(session, pending_user) == []
    assert idp.calls_to("update_user") == [(SUB, {"app_metadata": {"has_password": False, "bankid_pending": None}})]

  async def test_revokes_when_the_user_has_set_a_password_themselves(
    self, client: httpx.AsyncClient, pending_user: User, session: AsyncSession, idp: InMemoryIdentityProvider
  ) -> None:
    idp.users[SUB].app_metadata = {"bankid_pending": True, "has_password": True}
    await callback(client, code="xyz")
    assert await verified_at(session, pending_user) == []
    assert idp.calls_to("update_user") == [(SUB, {"app_metadata": {"has_password": True, "bankid_pending": None}})]

  async def test_only_clears_the_stale_flag_when_no_pending_row_is_left(
    self, client: httpx.AsyncClient, pending_user: User, session: AsyncSession, idp: InMemoryIdentityProvider
  ) -> None:
    await session.execute(text("UPDATE bankid_identities SET email_verified_at = now() - interval '1 day' WHERE user_id = :u"), {"u": pending_user.id})
    before = await verified_at(session, pending_user)
    await callback(client, code="xyz")
    assert await verified_at(session, pending_user) == before
    assert idp.calls_to("update_user") == [(SUB, {"app_metadata": {"has_password": False, "bankid_pending": None}})]

  async def test_leaves_the_identity_pending_and_still_redirects_when_the_promotion_write_fails(
    self, client: httpx.AsyncClient, pending_user: User, session: AsyncSession, idp: InMemoryIdentityProvider, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def boom(session: AsyncSession, user_id: Any) -> None:
      raise RuntimeError("boom")

    monkeypatch.setattr(callback_module, "_promote_pending", boom)
    assert location(await callback(client, code="xyz")) == "/"
    assert await verified_at(session, pending_user) == [None]
    assert idp.calls_to("update_user") == []

  # Not TS cases: what the Auth0 signal adds.

  async def test_leaves_the_identity_pending_while_the_address_is_unverified(
    self, client: httpx.AsyncClient, pending_user: User, session: AsyncSession, idp: InMemoryIdentityProvider
  ) -> None:
    idp.users[SUB].email_verified = False
    assert location(await callback(client, code="xyz")) == "/"
    assert await verified_at(session, pending_user) == [None]
    assert idp.calls_to("update_user") == []

  async def test_a_password_reset_wins_over_a_verified_address(
    self, client: httpx.AsyncClient, pending_user: User, session: AsyncSession, idp: InMemoryIdentityProvider
  ) -> None:
    # The pre-hijacking case itself: the real owner's reset verified the address at the provider. The reset is the
    # stronger fact, so the BankID holder never gets the account.
    idp.users[SUB].last_password_reset = "2026-11-16T09:00:00.000Z"
    assert idp.users[SUB].email_verified is True
    await callback(client, code="xyz", next="/reset-password")
    assert await verified_at(session, pending_user) == []
    assert "bankid_linked" not in idp.users[SUB].app_metadata

  async def test_still_revokes_on_a_recovery_link_that_reaches_the_api(
    self, client: httpx.AsyncClient, pending_user: User, session: AsyncSession, idp: InMemoryIdentityProvider
  ) -> None:
    assert location(await callback(client, token_hash="abc", type="recovery", next="/reset-password")) == "/reset-password"
    assert await verified_at(session, pending_user) == []
    assert idp.calls_to("update_user") == [(SUB, {"app_metadata": {"has_password": False, "bankid_pending": None}})]

  async def test_reads_auth0_s_last_password_reset_into_the_identity_user(self) -> None:
    from api.auth.identity import _identity_user

    user = _identity_user({"user_id": SUB, "email": EMAIL, "email_verified": True, "last_password_reset": "2026-11-16T09:00:00.000Z"})
    assert user.last_password_reset == "2026-11-16T09:00:00.000Z"
    assert callback_module.has_foreign_credential(user) is True
    assert _identity_user({"user_id": SUB, "email": EMAIL}).last_password_reset is None


# --- Email-change links ------------------------------------------------------------------------------------------


def digest(token: str) -> str:
  return hashlib.sha256(token.encode()).hexdigest()


@pytest_asyncio.fixture
async def change_pending(session: AsyncSession, user: User, idp: InMemoryIdentityProvider) -> User:
  """A secure change old@ -> new@ awaiting both confirmations (tokens 'tok-current' and 'tok-new')."""
  await session.execute(
    text("""
      UPDATE users SET email = 'old@testbrand.example', email_change = 'new@testbrand.example',
             email_change_token_current = :c, email_change_token_new = :n, email_change_sent_at = :s
       WHERE id = :u
    """),
    {"c": digest("tok-current"), "n": digest("tok-new"), "s": datetime.now(UTC) - timedelta(minutes=5), "u": user.id},
  )
  idp.add_user(SUB, "old@testbrand.example")
  return user


class TestEmailChangeStatus:
  async def test_redirects_a_first_confirmation_without_a_session_to_the_partial_status_page(
    self, client: httpx.AsyncClient, as_user: Any, change_pending: User
  ) -> None:
    signed_out(as_user)
    assert location(await callback(client, token_hash="tok-current", type="email_change")) == "/auth/email-change?status=partial"

  async def test_redirects_the_completing_confirmation_to_the_done_status_page(
    self, client: httpx.AsyncClient, as_user: Any, change_pending: User, session: AsyncSession, idp: InMemoryIdentityProvider
  ) -> None:
    signed_out(as_user)
    await callback(client, token_hash="tok-current", type="email_change")
    assert location(await callback(client, token_hash="tok-new", type="email_change")) == "/auth/email-change?status=done"
    row = (
      await session.execute(
        text("SELECT u.email, u.email_change, p.email AS pemail FROM users u JOIN profiles p ON p.id = u.id WHERE u.id = :u"), {"u": change_pending.id}
      )
    ).one()
    assert (row.email, row.email_change, row.pemail) == ("new@testbrand.example", None, "new@testbrand.example")
    assert idp.users[SUB].email == "new@testbrand.example"

  async def test_redirects_an_invalid_or_expired_link_to_the_failed_status_page(
    self, client: httpx.AsyncClient, as_user: Any, change_pending: User, session: AsyncSession
  ) -> None:
    signed_out(as_user)
    assert location(await callback(client, token_hash="nope", type="email_change")) == "/auth/email-change?status=failed"
    await session.execute(text("UPDATE users SET email_change_sent_at = now() - interval '2 days' WHERE id = :u"), {"u": change_pending.id})
    assert location(await callback(client, token_hash="tok-current", type="email_change")) == "/auth/email-change?status=failed"

  async def test_keeps_the_generic_login_error_redirect_for_other_failed_types(self, client: httpx.AsyncClient, as_user: Any) -> None:
    signed_out(as_user)
    assert location(await callback(client, token_hash="th", type="signup")) == "/login?error=auth_error&flow=signup"


STOCK = "/auth/email-change?status="


class TestEmailChangeStockLinks:
  async def test_redirects_the_first_of_the_two_confirmations_message_to_the_partial_page(self, client: httpx.AsyncClient, as_user: Any) -> None:
    signed_out(as_user)
    message = "Confirmation link accepted. Please proceed to confirm link sent to the other email"
    assert location(await callback(client, flow="email_change", message=message)) == f"{STOCK}partial"

  async def test_redirects_a_dead_link_error_to_the_failed_page(self, client: httpx.AsyncClient, as_user: Any) -> None:
    signed_out(as_user)
    assert location(await callback(client, flow="email_change", error="access_denied", error_code="otp_expired")) == f"{STOCK}failed"

  async def test_reports_the_completing_click_code_as_done(self, client: httpx.AsyncClient, as_user: Any, user: User) -> None:
    signed_in(as_user)
    assert location(await callback(client, flow="email_change", code="pkce-code")) == f"{STOCK}done"

  async def test_reports_done_when_the_code_exchange_fails_in_a_browser_without_a_session(self, client: httpx.AsyncClient, as_user: Any) -> None:
    signed_out(as_user)
    assert location(await callback(client, flow="email_change", code="pkce-code")) == f"{STOCK}done"

  async def test_falls_back_to_the_pending_state_when_the_outcome_only_came_in_the_fragment(
    self, client: httpx.AsyncClient, as_user: Any, change_pending: User
  ) -> None:
    signed_in(as_user)
    assert location(await callback(client, flow="email_change")) == f"{STOCK}partial"

  async def test_reports_failed_when_nothing_can_be_read(self, client: httpx.AsyncClient, as_user: Any) -> None:
    signed_out(as_user)
    assert location(await callback(client, flow="email_change")) == f"{STOCK}failed"

  async def test_leaves_hook_style_token_hash_links_to_the_verify_branch(self, client: httpx.AsyncClient, as_user: Any, change_pending: User) -> None:
    signed_out(as_user)
    assert location(await callback(client, flow="email_change", token_hash="tok-new", type="email_change")) == f"{STOCK}partial"

  async def test_does_not_hijack_other_flows_that_carry_a_message_or_code(self, client: httpx.AsyncClient, as_user: Any, user: User) -> None:
    signed_in(as_user)
    assert "/auth/email-change" not in location(await callback(client, code="pkce-code"))


class TestCompanyInviteWithoutAnEmailClaim:
  async def test_accepts_the_company_invite_when_the_token_carries_no_email(
    self, client: httpx.AsyncClient, as_user: Any, user: User, session: AsyncSession, idp: InMemoryIdentityProvider
  ) -> None:
    # Auth0 access tokens carry no email unless the post-login Action adds it, and users.email is then NULL too:
    # the invitee's address comes from the identity provider.
    from api.auth.invite_tokens import hash_invite_token
    from api.tests.fixtures.pg import insert_company, insert_user

    await session.execute(text("UPDATE users SET email = NULL WHERE id = :u"), {"u": user.id})
    idp.add_user(SUB, "invitee@example.com")
    inviter = await insert_user(session)
    company = await insert_company(session, inviter)
    await session.execute(
      text("""
        INSERT INTO company_invitations (company_id, email, role, token_hash, invited_by, status, expires_at)
        VALUES (:c, 'Invitee@Example.com', 'member', :h, :u, 'pending', now() + interval '1 day')
      """),
      {"c": company, "h": hash_invite_token("gnubok_inv_company"), "u": inviter},
    )
    signed_in(as_user, email=None)
    answer = await callback(client, code="xyz", invite_token="gnubok_inv_company")
    assert location(answer) == "/"
    assert answer["delete_cookies"] == ["gnubok-invite-token"]
    assert [c["name"] for c in answer["set_cookies"]] == ["gnubok-company-id"]
    role = (await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company, "u": user.id})).scalar_one()
    assert role == "member"

  async def test_accepts_an_invite_to_a_company_the_user_already_belongs_to_as_the_ts_did(
    self, client: httpx.AsyncClient, as_user: Any, user: User, session: AsyncSession, idp: InMemoryIdentityProvider
  ) -> None:
    # The TS never read the insert's error: an invitee who is already a member still gets the invite marked accepted,
    # the company cookie and the invite cookie cleared. The existing membership is left as it was.
    from api.auth.invite_tokens import hash_invite_token
    from api.tests.fixtures.pg import insert_company, insert_user

    inviter = await insert_user(session)
    company = await insert_company(session, inviter)
    await session.execute(
      text("INSERT INTO company_members (company_id, user_id, role, source) VALUES (:c, :u, 'admin', 'direct')"), {"c": company, "u": user.id}
    )
    invite_id = (
      await session.execute(
        text("""
          INSERT INTO company_invitations (company_id, email, role, token_hash, invited_by, status, expires_at)
          VALUES (:c, :e, 'member', :h, :u, 'pending', now() + interval '1 day') RETURNING id
        """),
        {"c": company, "e": EMAIL, "h": hash_invite_token("gnubok_inv_member"), "u": inviter},
      )
    ).scalar_one()
    signed_in(as_user)
    answer = await callback(client, code="xyz", invite_token="gnubok_inv_member")
    assert location(answer) == "/"
    assert answer["delete_cookies"] == ["gnubok-invite-token"]
    assert [(c["name"], c["value"]) for c in answer["set_cookies"]] == [("gnubok-company-id", str(company))]
    status = (await session.execute(text("SELECT status FROM company_invitations WHERE id = :i"), {"i": invite_id})).scalar_one()
    assert status == "accepted"
    role = (await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company, "u": user.id})).scalar_one()
    assert role == "admin"


async def users_has_password(session: AsyncSession, sub: str) -> bool | None:
  return (await session.execute(text("SELECT has_password FROM users WHERE auth0_sub = :s"), {"s": sub})).scalar_one_or_none()


class TestPasswordResetAdoption:
  """No TS counterpart: Accounted's reset saved the password through POST /account/password, which flipped
  has_password. Auth0's ticket page never calls the API, so the first sign-in after the reset flips it
  (adopt_provider_password, DECISIONS 2026-11-16 auth gate) and asks the page for a fresh token."""

  async def test_flips_has_password_after_a_reset_at_the_provider(
    self, client: httpx.AsyncClient, as_user: Any, session: AsyncSession, idp: InMemoryIdentityProvider
  ) -> None:
    idp.add_user(SUB, EMAIL, app_metadata={"has_password": False, "bankid_linked": True}, last_password_reset="2026-11-16T10:00:00.000Z")
    signed_in(as_user, app_metadata={"has_password": False, "bankid_linked": True})
    answer = await callback(client, code="xyz")
    assert answer["refresh_session"] is True
    assert idp.users[SUB].app_metadata == {"has_password": True, "bankid_linked": True}
    assert await users_has_password(session, SUB) is True

  async def test_leaves_a_bankid_only_account_without_a_reset_alone(
    self, client: httpx.AsyncClient, as_user: Any, session: AsyncSession, idp: InMemoryIdentityProvider
  ) -> None:
    idp.add_user(SUB, EMAIL, app_metadata={"has_password": False, "bankid_linked": True})
    signed_in(as_user, app_metadata={"has_password": False, "bankid_linked": True})
    answer = await callback(client, code="xyz")
    assert answer["refresh_session"] is False
    assert idp.calls_to("update_user") == []
    assert await users_has_password(session, SUB) is False

  async def test_asks_for_a_fresh_token_when_the_provider_already_holds_the_flag(
    self, client: httpx.AsyncClient, as_user: Any, session: AsyncSession, idp: InMemoryIdentityProvider
  ) -> None:
    idp.add_user(SUB, EMAIL, app_metadata={"has_password": True})
    signed_in(as_user, app_metadata={"has_password": False})
    answer = await callback(client, code="xyz")
    assert answer["refresh_session"] is True
    assert idp.calls_to("update_user") == []
    assert await users_has_password(session, SUB) is True

  async def test_never_reads_the_provider_for_a_token_that_is_not_bankid_only(
    self, client: httpx.AsyncClient, as_user: Any, idp: InMemoryIdentityProvider
  ) -> None:
    idp.add_user(SUB, EMAIL, last_password_reset="2026-11-16T10:00:00.000Z")
    signed_in(as_user, app_metadata={"provider": "email"})
    answer = await callback(client, code="xyz")
    assert answer["refresh_session"] is False
    assert idp.calls_to("get_user") == []

  async def test_a_provider_failure_never_blocks_the_sign_in(self, client: httpx.AsyncClient, as_user: Any, idp: InMemoryIdentityProvider) -> None:
    idp.fail["get_user"] = RuntimeError("down")
    signed_in(as_user, app_metadata={"has_password": False})
    answer = await callback(client, code="xyz")
    assert answer["refresh_session"] is False
    assert location(answer) == "/"
