"""Port of src/extensions/general/mail/__tests__/connect-gate.test.ts, routes.test.ts and oauth-callback.test.ts: the mail routes
as a browser reaches them, through the dispatcher (which enforces authentication and MFA), against Postgres and a faked Google.

The Gmail OAuth callback must be completed by the user who started it: the signed state proves the flow was started by us for that
user, not that the browser now finishing it is that user's. Google's authorize URL is shareable, so a victim lured into approving
a consent someone else started would have THEIR mailbox saved under the initiator's company."""

from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.auth import require_auth as require_auth_module
from api.auth.schemas import UserInfo
from api.auth.session_gate import api_session_gate
from api.common import route_context
from api.common.route_context import request_user
from api.mail.connect_gate import is_mail_connect_enabled
from api.mail.token_crypto import create_oauth_flow, create_oauth_state, decrypt_token, encrypt_token, pkce_s256_challenge, verify_oauth_state
from api.models.user import User
from api.settings import settings
from api.tests.channels.conftest import APP_URL, BRAND_ORIGIN, GMAIL_SCOPE, connection_rows, insert_connection, mail_audits
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user, set_active_company
from api.tests.import_export.backup_wire import Wire, answer
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROOT = "/extensions/ext/mail"
CALLBACK = f"{ROOT}/oauth/callback"
OPEN_ID_ONLY = "openid https://www.googleapis.com/auth/userinfo.email"
JSON = {"accept": "application/json"}


class World:
  """The signed-in owner of an active company, in a hosted deployment whose Google is `wire`."""

  def __init__(self, app: FastAPI, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, wire: Wire, patch: pytest.MonkeyPatch) -> None:
    self.app, self.client, self.session, self.wire, self.patch = app, client, session, wire, patch
    self.user, self.company = user.id, company

    async def with_session(scope: Any, receive: Any, send: Any) -> None:
      # The state the session middleware sets in production; the callback, a route without a context, reads it.
      scope.setdefault("state", {})["async_session"] = session
      await app(scope, receive, send)

    client._transport = httpx.ASGITransport(app=with_session)
    self.sessions_read = 0
    self.signed_in: UserInfo | None = UserInfo(sub=user.auth0_sub, email=user.email)

    async def request_user_now(_request: Any) -> UserInfo | None:
      self.sessions_read += 1
      return self.signed_in

    patch.setattr(route_context, "request_user", request_user_now)

  async def role(self, role: str) -> None:
    await self.session.execute(
      text("UPDATE company_members SET role = :r WHERE company_id = :c AND user_id = :u"), {"r": role, "c": self.company, "u": self.user}
    )

  async def sign_in_someone_else(self) -> None:
    other = await insert_user(self.session)
    self.signed_in = UserInfo(sub=f"auth0|{other}", email=f"pg-real-{other}@test.invalid")

  async def anonymous(self, method: str, path: str) -> httpx.Response:
    override = self.app.dependency_overrides.pop(request_user)
    try:
      async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test") as anonymous:
        return await anonymous.request(method, ROOT + path)
    finally:
      self.app.dependency_overrides[request_user] = override

  def state(self, code_verifier: str | None = None, origin: str | None = None) -> str:
    return create_oauth_state(str(self.user), str(self.company), code_verifier, origin)

  def google_grants(self, scope: str = GMAIL_SCOPE, refresh_token: str | None = "refresh-1", *then: httpx.Response | Exception) -> None:
    tokens = {"access_token": "access-1", "expires_in": 3600, "scope": scope, **({"refresh_token": refresh_token} if refresh_token else {})}
    self.wire.answers(answer(tokens), *(then or (answer({"emailAddress": "Ekonomi@example.se"}),)))

  async def callback(self, **params: str) -> str:
    """Where the callback sends the browser."""
    response = await self.client.get(CALLBACK, params=params)
    assert response.status_code == 307, response.text
    return response.headers["location"]

  async def completed(self, state: str | None = None) -> str:
    return await self.callback(code="google-code", state=state or self.state())

  async def saved(self) -> list[dict[str, Any]]:
    return await connection_rows(self.session, self.company)


@pytest_asyncio.fixture
async def world(
  app: FastAPI, client: httpx.AsyncClient, session: AsyncSession, user: User, wire: Wire, mail_settings: pytest.MonkeyPatch, mail_registered: None
) -> World:
  company = await insert_company(session, user.id)
  await insert_company_member(session, company, user.id, "owner")
  await set_active_company(session, user.id, company)
  mail_settings.setattr(settings, "GOOGLE_MAIL_CONNECT_COMPANY_IDS", str(company))
  return World(app, client, session, user, company, wire, mail_settings)


class TestIsMailConnectEnabled:
  @pytest.mark.parametrize(("raw", "enabled"), [(None, False), ("", False), (" , ", False), ("*", True), ("other, company-1 ", True), ("other", False)])
  async def test_the_allowlist(self, mail_settings: pytest.MonkeyPatch, raw: str | None, enabled: bool) -> None:
    # Withheld from every company when the allowlist is unset; a star opens for everybody, else listed companies only.
    mail_settings.setattr(settings, "GOOGLE_MAIL_CONNECT_COMPANY_IDS", "")
    assert is_mail_connect_enabled("company-1", raw) is enabled

  async def test_never_gates_a_self_hosted_install_which_runs_its_own_google_app(self, mail_settings: pytest.MonkeyPatch) -> None:
    mail_settings.setattr(settings, "GOOGLE_MAIL_CONNECT_COMPANY_IDS", "")
    mail_settings.setattr(settings, "SELF_HOSTED", "true")
    assert is_mail_connect_enabled("company-1") is True


class TestStart:
  async def _start(self, world: World, **headers: str) -> httpx.Response:
    return await world.client.post(f"{ROOT}/oauth/start", headers=headers)

  async def test_answers_401_without_a_session_and_never_mints_a_consent_url(self, world: World) -> None:
    response = await world.anonymous("POST", "/oauth/start")
    assert response.status_code == 401
    assert "url" not in response.json()

  async def test_answers_403_for_a_session_that_has_not_completed_mfa(self, world: World) -> None:
    async def not_assured(_info: Any) -> bool:
      return False

    world.patch.setattr(require_auth_module, "mfa_step_up_applies", lambda _info: True)
    world.patch.setattr(require_auth_module, "session_is_mfa_assured", not_assured)
    # The dispatcher's own answer: the session gate in front (Accounted's proxy) refuses first.
    world.app.dependency_overrides[api_session_gate] = lambda: None
    try:
      response = await self._start(world)
    finally:
      world.app.dependency_overrides.pop(api_session_gate, None)
    assert response.status_code == 403
    assert "url" not in response.json()

  async def test_answers_403_to_a_viewer_who_may_not_connect_a_mailbox_to_the_books(self, world: World) -> None:
    await world.role("viewer")
    response = await self._start(world)
    assert response.status_code == 403
    assert "url" not in response.json()

  async def test_answers_400_when_the_deployment_has_no_gmail_oauth_client(self, world: World) -> None:
    world.patch.setattr(settings, "GOOGLE_MAIL_CLIENT_ID", "")
    response = await self._start(world)
    assert (response.status_code, response.json()) == (400, {"error": "provider_not_configured"})

  async def test_refuses_to_start_a_consent_for_a_company_that_is_not_allowlisted(self, world: World) -> None:
    world.patch.setattr(settings, "GOOGLE_MAIL_CONNECT_COMPANY_IDS", "")
    response = await self._start(world)
    assert (response.status_code, response.json()) == (403, {"error": "connect_disabled"})

  async def test_returns_a_consent_url_bound_to_the_signed_in_user_and_the_resolved_company(self, world: World) -> None:
    response = await self._start(world, origin=APP_URL)
    assert response.status_code == 200
    url = response.json()["url"]
    assert url.split("?")[0] == "https://accounts.google.com/o/oauth2/v2/auth"
    params = dict(parse_qsl(urlsplit(url).query))
    # Registered in the Google console: the slug and the path are pinned.
    assert params["redirect_uri"] == f"{APP_URL}/extensions/ext/mail/oauth/callback"
    assert params["scope"] == GMAIL_SCOPE
    verified = verify_oauth_state(params["state"])
    assert verified is not None
    assert (verified.user_id, verified.company_id, verified.origin) == (str(world.user), str(world.company), APP_URL)
    # PKCE: an S256 challenge goes out, and the verifier stays sealed in the state.
    assert verified.code_verifier is not None
    assert (params["code_challenge_method"], params["code_challenge"]) == ("S256", pkce_s256_challenge(verified.code_verifier))

  @pytest.mark.parametrize(("page", "sealed"), [(BRAND_ORIGIN, BRAND_ORIGIN), ("https://evil.example", APP_URL)])
  async def test_seals_the_brand_origin_the_consent_started_on_and_the_canonical_one_for_any_other_host(self, world: World, page: str, sealed: str) -> None:
    response = await self._start(world, origin=page)
    params = dict(parse_qsl(urlsplit(response.json()["url"]).query))
    assert params["redirect_uri"] == f"{APP_URL}/extensions/ext/mail/oauth/callback"
    verified = verify_oauth_state(params["state"])
    assert verified is not None
    assert (verified.user_id, verified.origin) == (str(world.user), sealed)


class TestTheCompletingSessionMustBeTheInitiator:
  async def test_saves_the_grant_for_the_state_user_when_the_session_is_that_user(self, world: World) -> None:
    world.google_grants()
    assert await world.completed() == f"{APP_URL}/settings/mail?mail=connected"
    [row] = await world.saved()
    assert (row["provider"], row["email_address"], row["connected_by"], row["scopes"]) == ("gmail", "ekonomi@example.se", world.user, [GMAIL_SCOPE])
    assert decrypt_token(row["encrypted_refresh_token"]) == "refresh-1"
    # The address is read with the freshly granted token, under the one scope.
    assert world.wire.urls() == ["https://oauth2.googleapis.com/token", "https://gmail.googleapis.com/gmail/v1/users/me/profile"]
    assert world.wire.headers("authorization")[1] == "Bearer access-1"
    assert [audit["user_id"] for audit in await mail_audits(world.session, world.company)] == [world.user]

  async def test_the_web_apps_page_gets_the_redirect_as_json(self, world: World) -> None:
    world.google_grants()
    response = await world.client.get(CALLBACK, params={"code": "c", "state": world.state()}, headers=JSON)
    assert (response.status_code, response.json()) == (200, {"redirect": f"{APP_URL}/settings/mail?mail=connected"})
    world.signed_in = None
    response = await world.client.get(CALLBACK, params={"code": "c", "state": world.state()}, headers=JSON)
    assert response.json()["redirect"].startswith(f"{APP_URL}/login?next=")

  async def test_saves_nothing_when_gmail_returns_no_address_for_the_grant(self, world: World) -> None:
    world.google_grants(GMAIL_SCOPE, "refresh-1", answer({"messagesTotal": 0}))
    assert await world.completed() == f"{APP_URL}/settings/mail?mail=no_address"
    assert await world.saved() == []

  async def test_refuses_a_completion_by_a_different_signed_in_user(self, world: World) -> None:
    # The victim was lured into approving the owner's consent.
    await world.sign_in_someone_else()
    assert await world.completed() == f"{APP_URL}/settings/mail?mail=mismatch"
    assert world.wire.requests == []
    assert await world.saved() == []

  async def test_sends_a_sessionless_completion_to_login_with_the_callback_as_next(self, world: World) -> None:
    world.signed_in = None
    state = world.state()
    location = urlsplit(await world.completed(state))
    assert (f"{location.scheme}://{location.netloc}", location.path) == (APP_URL, "/login")
    # Same-origin path and query, the only form the login page accepts: signing in re-runs the callback with the same code and
    # state.
    following = urlsplit(parse_qs(location.query)["next"][0])
    assert (following.netloc, following.path) == ("", CALLBACK)
    assert parse_qs(following.query) == {"code": ["google-code"], "state": [state]}
    assert world.wire.requests == []

  async def test_still_rejects_a_forged_or_expired_state_before_ever_reading_the_session(self, world: World) -> None:
    assert await world.completed("not-a-real-state") == f"{APP_URL}/settings/mail?mail=expired"
    assert world.sessions_read == 0


class TestWhatGoogleReturnedDecidesWhatIsSaved:
  async def test_refuses_a_grant_whose_gmail_box_was_unticked_saves_nothing_and_revokes_it(self, world: World) -> None:
    world.google_grants(OPEN_ID_ONLY, "refresh-1", answer({}))
    assert await world.completed() == f"{APP_URL}/settings/mail?mail=scope_missing"
    assert await world.saved() == []
    # Not even asked for the address (the profile call needs the scope too), and the unused grant does not linger.
    assert world.wire.urls()[1:] == ["https://oauth2.googleapis.com/revoke"]
    assert world.wire.form(1) == {"token": "refresh-1"}

  async def test_revokes_with_the_access_token_when_the_scopeless_grant_carried_no_refresh_token(self, world: World) -> None:
    world.google_grants("openid", None, answer({}))
    assert await world.completed() == f"{APP_URL}/settings/mail?mail=scope_missing"
    assert world.wire.form(1) == {"token": "access-1"}

  async def test_still_answers_scope_missing_when_google_does_not_confirm_the_revocation(self, world: World) -> None:
    world.google_grants("openid", "refresh-1", TimeoutError("slow"))
    assert await world.completed() == f"{APP_URL}/settings/mail?mail=scope_missing"
    assert await world.saved() == []

  # gmail.readonly next to other scopes, and an unstated list, which is the scope requested (RFC 6749 5.1).
  @pytest.mark.parametrize("scope", [f"openid {GMAIL_SCOPE} https://www.googleapis.com/auth/userinfo.email", ""])
  async def test_keeps_a_grant_that_can_read_gmail(self, world: World, scope: str) -> None:
    world.google_grants(scope)
    assert await world.completed() == f"{APP_URL}/settings/mail?mail=connected"
    assert "https://oauth2.googleapis.com/revoke" not in world.wire.urls()

  async def test_answers_no_refresh_token_and_leaves_the_existing_grant_alone(self, world: World) -> None:
    # Google withholds one when the account already holds a grant for this client, which another company may be using.
    world.google_grants(GMAIL_SCOPE, None)
    assert await world.completed() == f"{APP_URL}/settings/mail?mail=no_refresh_token"
    assert len(world.wire.requests) == 1
    assert await world.saved() == []

  async def test_answers_denied_when_the_person_declined_on_google_before_anything_else_runs(self, world: World) -> None:
    assert await world.callback(error="access_denied", state=world.state()) == f"{APP_URL}/settings/mail?mail=denied"
    assert (world.sessions_read, world.wire.requests) == (0, [])

  async def test_answers_invalid_for_a_callback_missing_its_code_or_state(self, world: World) -> None:
    assert await world.callback(state=world.state()) == f"{APP_URL}/settings/mail?mail=invalid"
    assert await world.callback(code="google-code") == f"{APP_URL}/settings/mail?mail=invalid"
    assert world.wire.requests == []

  async def test_rechecks_the_connect_gate_at_completion(self, world: World) -> None:
    world.patch.setattr(settings, "GOOGLE_MAIL_CONNECT_COMPANY_IDS", "another-company")
    assert await world.completed() == f"{APP_URL}/settings/mail?mail=failed"
    # Refused before the exchange, so no grant is even issued a token.
    assert world.wire.requests == []

  async def test_saves_nothing_for_a_company_archived_since_the_consent_started(self, world: World) -> None:
    await world.session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": world.company})
    assert await world.completed() == f"{APP_URL}/settings/mail?mail=failed"
    assert world.wire.requests == []

  async def test_saves_nothing_for_someone_who_has_become_a_viewer_since_the_consent_started(self, world: World) -> None:
    await world.role("viewer")
    assert await world.completed() == f"{APP_URL}/settings/mail?mail=failed"
    assert world.wire.requests == []

  async def test_redeems_the_code_with_the_pkce_verifier_sealed_in_the_state(self, world: World) -> None:
    world.google_grants()
    await world.completed(world.state("verifier-from-start"))
    assert (world.wire.form(0)["code"], world.wire.form(0)["code_verifier"]) == ("google-code", "verifier-from-start")

  async def test_still_completes_a_flow_started_without_a_verifier(self, world: World) -> None:
    world.google_grants()
    assert await world.completed() == f"{APP_URL}/settings/mail?mail=connected"
    assert "code_verifier" not in world.wire.form(0)

  async def test_answers_failed_when_the_code_exchange_itself_fails_saving_nothing(self, world: World) -> None:
    world.wire.answers(answer({"error": "invalid_grant"}, 400))
    assert await world.completed() == f"{APP_URL}/settings/mail?mail=failed"
    assert await world.saved() == []


class TestAConsentStartedOnAWhiteLabelDomain:
  """Google redirects every consent to the one registered callback on the canonical host, where someone who started on a brand
  domain has no session: every exit goes to the origin sealed in the state."""

  def _state(self, world: World) -> str:
    return create_oauth_flow(str(world.user), str(world.company), BRAND_ORIGIN).state

  async def test_sends_the_signed_out_callback_to_the_login_on_the_brand_host_saving_nothing(self, world: World) -> None:
    world.signed_in = None
    state = self._state(world)
    location = urlsplit(await world.completed(state))
    assert (f"{location.scheme}://{location.netloc}", location.path) == (BRAND_ORIGIN, "/login")
    following = urlsplit(parse_qs(location.query)["next"][0])
    assert (following.path, parse_qs(following.query)["state"]) == (CALLBACK, [state])
    assert world.wire.requests == []

  async def test_completes_on_the_brand_host_with_the_canonical_redirect_uri_and_lands_there(self, world: World) -> None:
    world.google_grants()
    response = await world.client.get(CALLBACK, params={"code": "c", "state": self._state(world)}, headers={"origin": BRAND_ORIGIN})
    assert response.headers["location"] == f"{BRAND_ORIGIN}/settings/mail?mail=connected"
    # Both OAuth legs must send the redirect URI registered with Google.
    assert world.wire.form(0)["redirect_uri"] == f"{APP_URL}/extensions/ext/mail/oauth/callback"
    assert len(await world.saved()) == 1

  async def test_returns_a_denied_consent_to_the_brand_host(self, world: World) -> None:
    assert await world.callback(error="access_denied", state=self._state(world)) == f"{BRAND_ORIGIN}/settings/mail?mail=denied"

  async def test_returns_a_completion_by_a_different_user_to_the_brand_host_saving_nothing(self, world: World) -> None:
    await world.sign_in_someone_else()
    assert await world.completed(self._state(world)) == f"{BRAND_ORIGIN}/settings/mail?mail=mismatch"
    assert world.wire.requests == []

  async def test_keeps_a_state_without_an_origin_on_the_canonical_host(self, world: World) -> None:
    world.signed_in = None
    assert (await world.completed()).startswith(f"{APP_URL}/login?")


class TestConnections:
  async def test_answers_401_without_a_session(self, world: World) -> None:
    assert (await world.anonymous("GET", "/connections")).status_code == 401

  async def test_lists_the_mailboxes_of_the_resolved_company_only_and_whether_a_new_consent_may_start(self, world: World) -> None:
    connection = await insert_connection(world.session, world.company, world.user)
    other = await insert_company(world.session, world.user, name="Annat AB")
    await insert_connection(world.session, other, world.user, email_address="annat@example.se")
    # Existing mailboxes are still listed while new consents are withheld.
    for allowlist, enabled in (("", False), ("*", True)):
      world.patch.setattr(settings, "GOOGLE_MAIL_CONNECT_COMPANY_IDS", allowlist)
      response = await world.client.get(f"{ROOT}/connections")
      assert response.status_code == 200
      data = response.json()["data"]
      assert [(row["id"], row["emailAddress"], row["status"]) for row in data["connections"]] == [(str(connection), "ekonomi@nordvik.se", "active")]
      assert (data["configured"], data["connectEnabled"]) == (True, enabled)


class TestDisconnect:
  async def _remove(self, world: World, connection: UUID | str) -> httpx.Response:
    return await world.client.delete(f"{ROOT}/connections", params={"id": str(connection)})

  async def _connection(self, world: World, connected_by: UUID | None) -> UUID:
    return await insert_connection(world.session, world.company, connected_by, encrypted_refresh_token=encrypt_token("r"))

  async def test_answers_401_without_a_session_and_disconnects_nothing(self, world: World) -> None:
    connection = await self._connection(world, world.user)
    assert (await world.anonymous("DELETE", f"/connections?id={connection}")).status_code == 401
    assert len(await world.saved()) == 1

  @pytest.mark.parametrize("role", ["viewer", "member"])
  async def test_answers_403_to_a_viewer_or_plain_member_cutting_off_a_colleagues_mailbox(self, world: World, role: str) -> None:
    await world.role(role)
    connection = await self._connection(world, await insert_user(world.session))
    response = await self._remove(world, connection)
    assert (response.status_code, response.json()) == (403, {"error": "disconnect_not_allowed"})
    assert len(await world.saved()) == 1

  async def test_lets_the_person_who_connected_the_mailbox_disconnect_it_whatever_their_role_now(self, world: World) -> None:
    # Reducing access is always safe for the owner of the grant.
    await world.role("viewer")
    world.wire.answers(answer({}))
    response = await self._remove(world, await self._connection(world, world.user))
    assert (response.status_code, response.json()) == (200, {"data": {"disconnected": True}})
    assert await world.saved() == []
    [audit] = await mail_audits(world.session, world.company)
    assert (audit["user_id"], audit["new_state"]) == (world.user, {"provider_revocation": "revoked"})

  @pytest.mark.parametrize("erased", [False, True])
  async def test_lets_an_admin_disconnect_a_colleagues_mailbox_and_one_whose_connector_was_erased(self, world: World, erased: bool) -> None:
    await world.role("admin")
    world.wire.answers(answer({}))
    connection = await self._connection(world, None if erased else await insert_user(world.session))
    assert (await self._remove(world, connection)).status_code == 200
    assert await world.saved() == []

  async def test_answers_404_for_a_mailbox_this_company_does_not_have(self, world: World) -> None:
    other = await insert_company(world.session, world.user, name="Annat AB")
    elsewhere = await insert_connection(world.session, other, world.user)
    for connection in (uuid4(), elsewhere):
      assert (await self._remove(world, connection)).status_code == 404
    assert len(await connection_rows(world.session, other)) == 1

  async def test_answers_400_without_an_id_and_for_one_that_is_not_a_connection_id(self, world: World) -> None:
    missing = await world.client.delete(f"{ROOT}/connections")
    assert (missing.status_code, missing.json()) == (400, {"error": "missing_id"})
    malformed = await self._remove(world, "not-a-uuid")
    assert (malformed.status_code, malformed.json()) == (400, {"error": "invalid_id"})
