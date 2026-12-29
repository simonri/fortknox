"""The arcim-migration routes through the real dispatcher and database, the paths the ported tests replace: who may call
them, the tenant boundary, and the OAuth state and handoff rows (connect, callback, accept, disconnect)."""

from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
from api.companies import branding
from api.migration_providers import connect_routes, provider_client
from api.models.user import User
from api.settings import settings
from api.tests.import_export.arcim import APP_URL, CALLBACK_PATH, Fakes, insert_consent, insert_token, json_of, make_request, text_of
from api.tests.parties.conftest import anonymous, as_viewer
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("arcim_registered")]

BASE = "/extensions/ext/arcim-migration"
BRAND_ORIGIN = "https://books.example.org"
JSON_HOP = {"accept": "application/json"}


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch, user: User) -> Fakes:
  """Only what leaves the building is replaced: the provider, and the session of the browser that comes back."""
  fakes = Fakes(monkeypatch)
  fakes.patch(provider_client, "get_auth_url", lambda provider, state, redirect_uri, **_: f"https://login.test/?state={state}&redirect_uri={redirect_uri}")
  fakes.patch(provider_client, "exchange_auth_token")
  fakes.patch(connect_routes, "_session_user_id", str(user.id))
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", APP_URL)
  monkeypatch.setattr(settings, "FORTNOX_REDIRECT_URI", "")
  monkeypatch.setattr(settings, "CREDENTIALS_ENCRYPTION_KEY", "test-secret-for-the-handoff")
  return fakes


async def finish(session: AsyncSession, params: dict[str, str], *, origin: str = APP_URL) -> Any:
  """The callback, as the web app's page calls it: over the app's own session, which this test shares."""
  request = make_request(f"https://api.example.test{CALLBACK_PATH}", params=params, headers={**JSON_HOP, "origin": origin})
  request.state.async_session = session
  return json_of(await connect_routes.callback(request, None))


async def start(client: httpx.AsyncClient, *, origin: str = APP_URL) -> tuple[str, str]:
  """POST /connect for Fortnox: the consent and the state the login URL carries."""
  response = await client.post(f"{BASE}/connect", json={"provider": "fortnox"}, headers={"origin": origin})
  assert response.status_code == 200, response.text
  body = response.json()
  return body["consentId"], parse_qs(urlsplit(body["authUrl"]).query)["state"][0]


@pytest.mark.parametrize(
  ("method", "path"),
  [("GET", "status"), ("POST", "connect"), ("GET", "preview"), ("GET", "sie-data"), ("POST", "import-sie"), ("POST", "migrate"), ("DELETE", "disconnect")],
)
async def test_needs_a_session(app: FastAPI, method: str, path: str) -> None:
  assert (await anonymous(app, method, f"{BASE}/{path}")).status_code == 401


@pytest.mark.parametrize("path", ["connect", "submit-token", "import-sie", "migrate", "reconcile", "import-documents", "accept"])
async def test_a_viewer_writes_nothing(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, path: str) -> None:
  await as_viewer(session, company, user)
  assert (await client.post(f"{BASE}/{path}", json={})).status_code == 403


class TestConnectAndCallback:
  async def test_connects_once_and_stores_nothing_in_the_answer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, fakes: Fakes) -> None:
    consent_id, state = await start(client)
    row = (await session.execute(text("SELECT company_id, status, provider FROM provider_consents WHERE id = :id"), {"id": consent_id})).one()
    assert tuple(row) == (company, 0, "fortnox")

    outcome = (await finish(session, {"state": state, "code": "C"}))["outcome"]
    assert outcome["post"] == {"type": "arcim-oauth-success", "consentId": consent_id}
    assert (outcome["targetOrigin"], outcome["close"]) == (APP_URL, True)
    assert outcome["fallbackUrl"] == f"{APP_URL}/import?migration=connected&consentId={consent_id}"
    assert fakes.exchange_auth_token.args == [(consent_id, "fortnox", "C", f"{APP_URL}{CALLBACK_PATH}")]

    replay = (await finish(session, {"state": state, "code": "C"}))["outcome"]
    assert replay["message"] == connect_routes.STATE_REJECTED_MESSAGE
    assert len(fakes.exchange_auth_token.calls) == 1

  @pytest.mark.usefixtures("company")
  async def test_a_cancel_leaves_the_state_for_the_approval(self, client: httpx.AsyncClient, session: AsyncSession, fakes: Fakes) -> None:
    _, state = await start(client)
    cancelled = (await finish(session, {"state": state, "error": "access_denied"}))["outcome"]
    assert cancelled["post"]["cancelled"] is True
    approved = (await finish(session, {"state": state, "code": "C"}))["outcome"]
    assert approved["post"]["type"] == "arcim-oauth-success"

  @pytest.mark.usefixtures("company")
  async def test_another_users_browser_cannot_finish_the_login(self, client: httpx.AsyncClient, session: AsyncSession, fakes: Fakes) -> None:
    consent_id, state = await start(client)
    fakes._session_user_id.answer = str(uuid4())
    refused = await finish(session, {"state": state, "code": "C"})
    assert refused["outcome"]["post"]["type"] == "arcim-oauth-error"
    assert consent_id not in str(refused)
    assert not fakes.exchange_auth_token.calls

  @pytest.mark.usefixtures("company")
  async def test_a_brand_domain_gets_the_code_through_a_sealed_handoff(
    self, client: httpx.AsyncClient, session: AsyncSession, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def lookup(*_args: Any, **_options: Any) -> Any:
      return SimpleNamespace(domain="books.example.org")

    monkeypatch.setattr(branding, "resolve_brand_by_host", lookup)
    consent_id, state = await start(client, origin=BRAND_ORIGIN)
    hop = (await finish(session, {"state": state, "code": "secret-code"}))["redirect"]
    assert hop.startswith(f"{BRAND_ORIGIN}{CALLBACK_PATH}?handoff=")
    assert "secret-code" not in hop
    stored = (await session.execute(text("SELECT to_jsonb(o)::text FROM provider_otc o WHERE consent_id = :c"), {"c": consent_id})).scalars().all()
    assert not any("secret-code" in row for row in stored)

    handoff = parse_qs(urlsplit(hop).query)["handoff"][0]
    # Another origin cannot claim it, and trying does not spend it.
    assert (await finish(session, {"handoff": handoff}))["outcome"]["message"] == connect_routes.STATE_REJECTED_MESSAGE
    done = (await finish(session, {"handoff": handoff}, origin=BRAND_ORIGIN))["outcome"]
    assert (done["post"]["type"], done["targetOrigin"]) == ("arcim-oauth-success", BRAND_ORIGIN)
    assert fakes.exchange_auth_token.args == [(consent_id, "fortnox", "secret-code", f"{APP_URL}{CALLBACK_PATH}")]
    assert (await finish(session, {"handoff": handoff}, origin=BRAND_ORIGIN))["outcome"]["post"]["type"] == "arcim-oauth-error"

  @pytest.mark.usefixtures("company")
  async def test_connecting_again_keeps_the_open_login_alive(self, client: httpx.AsyncClient, session: AsyncSession, fakes: Fakes) -> None:
    first, state = await start(client)
    second, _ = await start(client)
    assert first != second
    assert not await session.scalar(text("SELECT count(*) FROM provider_consents WHERE id = :id"), {"id": first})
    outcome = (await finish(session, {"state": state, "code": "C"}))["outcome"]
    assert outcome["post"] == {"type": "arcim-oauth-success", "consentId": second}
    assert fakes.exchange_auth_token.args[0][0] == second

  @pytest.mark.usefixtures("company", "fakes")
  async def test_a_plain_navigation_gets_the_page(self, client: httpx.AsyncClient, session: AsyncSession) -> None:
    _, state = await start(client)
    request = make_request(f"{APP_URL}{CALLBACK_PATH}", params={"state": state, "code": "C"}, headers={"accept": "text/html"})
    request.state.async_session = session
    assert "Anslutningen lyckades" in text_of(await connect_routes.callback(request, None))

  async def test_a_consent_with_stored_credentials_is_reused(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, fakes: Fakes) -> None:
    consent_id = await insert_consent(session, company, status=0)
    await insert_token(session, consent_id)
    body = (await client.post(f"{BASE}/connect", json={"provider": "fortnox"})).json()
    assert body == {"consentId": consent_id, "authType": "oauth", "alreadyConnected": True}
    assert not fakes.get_auth_url.calls

  @pytest.mark.usefixtures("company")
  async def test_refuses_an_unknown_or_dark_provider(self, client: httpx.AsyncClient) -> None:
    for body, code in (({}, "VALIDATION_ERROR"), ({"provider": "nope"}, "PROVIDER_INVALID"), ({"provider": "wint"}, "PROVIDER_INVALID")):
      response = await client.post(f"{BASE}/connect", json=body)
      assert (response.status_code, response.json()["error"]["code"]) == (400, code)


class TestAcceptAndDisconnect:
  @pytest.mark.parametrize(("method", "path"), [("POST", "accept"), ("DELETE", "disconnect")])
  async def test_another_companys_consent_is_not_found(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, method: str, path: str
  ) -> None:
    other = await make_company(session, user, active=False)
    consent_id = await insert_consent(session, other, status=0)
    response = await client.request(method, f"{BASE}/{path}", json={"consentId": consent_id})
    assert (response.status_code, response.json()["error"]["code"]) == (404, "PROVIDER_CONSENT_NOT_FOUND")
    assert await session.scalar(text("SELECT status FROM provider_consents WHERE id = :id"), {"id": consent_id}) == 0
    assert (await client.request(method, f"{BASE}/{path}", json={})).status_code == 400

  async def test_accepts_then_disconnects_with_its_tokens(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    consent_id = await insert_consent(session, company, status=0)
    await insert_token(session, consent_id)
    assert (await client.post(f"{BASE}/accept", json={"consentId": consent_id})).json() == {"success": True}
    assert await session.scalar(text("SELECT status FROM provider_consents WHERE id = :id"), {"id": consent_id}) == 1
    assert (await client.request("DELETE", f"{BASE}/disconnect", json={"consentId": consent_id})).json() == {"success": True}
    for table, column in (("provider_consents", "id"), ("provider_consent_tokens", "consent_id")):
      assert not await session.scalar(text(f"SELECT count(*) FROM {table} WHERE {column} = :id"), {"id": consent_id})
