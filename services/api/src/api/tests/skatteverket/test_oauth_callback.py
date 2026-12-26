"""The BankID callback skatteverket.api.02 ported with index.ts, on real oauth_flows rows: both hops, the initiator binding, the
refusals and the second delivery. The TS file's 46 cases (oauth-callback.test.ts) are skatteverket.api.04's."""

import json
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from api.auth.oauth_flow_binding import FLOW_INITIATOR_MISMATCH_MESSAGE
from api.auth.oauth_flows import create_oauth_flow, new_oauth_flow_id, peek_oauth_flow_handoff, peek_oauth_flow_state
from api.common import logger, route_context
from api.common.fetch_with_timeout import FetchTimeoutError
from api.skatteverket import oauth_callback as callback
from api.skatteverket.oauth_callback import CONSENT_DENIED, CONSENT_FAILED, CONSENT_UNAVAILABLE, STATE_REJECTED
from api.tests.fixtures.pg import insert_user
from api.tests.skatteverket.doors import Doors, make_request
from api.tests.skatteverket.world import World, answer
from sqlalchemy import text
from starlette.requests import Request
from starlette.responses import Response

pytestmark = pytest.mark.asyncio

APP = "https://instans.example.se"
BRAND = "https://brand.example"
OAUTH_HOST = "https://oauth.example"
PATH = "/extensions/ext/skatteverket/callback"


class Browser:
  """A browser on some origin, signed in as `user_id` (None: signed out)."""

  def __init__(self, doors: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
    self.doors = doors
    self.user_id: str | None = doors.user_id
    self.jobs: list[tuple[str, ...]] = []
    self.slept = 0
    self.monkeypatch = monkeypatch
    monkeypatch.setattr(callback, "enqueue_job", lambda actor, *args: self.jobs.append((actor, *args)))

    async def session_user(_callback: Any) -> str | None:
      return self.user_id

    async def sleep(_seconds: float) -> None:
      self.slept += 1

    monkeypatch.setattr(callback._Callback, "_session_user_id", session_user)
    monkeypatch.setattr(callback.asyncio, "sleep", sleep)
    doors.world.configure(FRONTEND_BASE_URL=APP, CREDENTIALS_ENCRYPTION_KEY="test-credentials-key")
    doors.world.brand("brand.example")
    # The hosted connector's signed states are the mcp module's; here a state is our own unless a case says otherwise.
    monkeypatch.setattr(callback.connect, "is_connector_state", lambda _state: False)
    self.token_answer(answer({"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600, "scope": "agd ska"}))

  def token_answer(self, reply: Any) -> None:
    self.doors.skv.on("/token", reply)

  def exchanged(self) -> list[dict[str, str]]:
    return [{key: value[0] for key, value in parse_qs(call.body or "").items()} for call in self.doors.skv.to("/token")]

  async def flow(self, origin: str, return_to: str | None = "/settings/skatteverket") -> str:
    state = new_oauth_flow_id()
    await create_oauth_flow(
      self.doors.session,
      id=state,
      kind="skatteverket",
      company_id=self.doors.company_id,
      user_id=self.doors.user_id,
      origin=origin,
      redirect_uri=f"{OAUTH_HOST}{PATH}",
      code_verifier="pkce-v",
      return_to=return_to,
    )
    return state

  def request(self, origin: str, query: dict[str, str], headers: dict[str, str] | None = None) -> Request:
    request = make_request("GET", "/callback", query=query, headers=headers)
    raw = [(name, value) for name, value in request.scope["headers"] if name != b"host"]
    host = urlsplit(origin).netloc.encode()
    return Request({**request.scope, "headers": [*raw, (b"host", host)], "state": {"async_session": self.doors.session}}, request.receive)

  async def visit(self, origin: str, **query: str) -> Response:
    return await callback.oauth_callback(self.request(origin, query))

  async def web_call(self, origin: str, **query: str) -> dict[str, Any]:
    """The web app's page on `origin` calling the API."""
    response = await callback.oauth_callback(self.request("https://api.example", query, {"accept": "application/json", "origin": origin}))
    assert response.status_code == 200
    return dict(json.loads(bytes(response.body)))

  async def connected(self) -> bool:
    return await self.doors.world.token_row(self.doors.company_id) is not None

  async def handoff(self, origin: str = BRAND, **provider: str) -> str:
    response = await self.visit(OAUTH_HOST, state=await self.flow(origin), **(provider or {"code": "code-1"}))
    return parse_qs(urlsplit(response.headers["location"]).query)["handoff"][0]


@pytest.fixture
def browser(doors: Doors, monkeypatch: pytest.MonkeyPatch) -> Browser:
  return Browser(doors, monkeypatch)


async def forget(browser: Browser) -> None:
  await browser.doors.session.execute(text("DELETE FROM skatteverket_tokens"))


def html(response: Response) -> str:
  return bytes(response.body).decode()


class TestTwoHops:
  async def test_hop_one_stashes_the_code_and_hop_two_exchanges_it(self, browser: Browser) -> None:
    await forget(browser)
    state = await browser.flow(BRAND)
    browser.user_id = None
    first = await browser.visit(OAUTH_HOST, state=state, code="code-1")
    location = first.headers["location"]
    assert (first.status_code, location.split("?")[0], first.headers["cache-control"]) == (302, f"{BRAND}{PATH}", "no-store")
    assert "code-1" not in location
    assert state not in location
    assert browser.exchanged() == []

    browser.user_id = browser.doors.user_id
    done = await browser.visit(BRAND, handoff=parse_qs(urlsplit(location).query)["handoff"][0])
    page = html(done)
    assert "Anslutningen lyckades" in page
    assert f'"{BRAND}/settings/skatteverket?skv_connected=true"' in page
    [sent] = browser.exchanged()
    assert (sent["code"], sent["code_verifier"], sent["redirect_uri"]) == ("code-1", "pkce-v", f"{OAUTH_HOST}{PATH}")
    assert await browser.connected()
    assert browser.jobs == [("skatteverket.post_connect_refresh", browser.doors.user_id, browser.doors.company_id)]

  async def test_a_denial_travels_through_the_handoff(self, browser: Browser) -> None:
    handoff = await browser.handoff(error="access_denied", error_description="User said no")
    page = html(await browser.visit(BRAND, handoff=handoff))
    assert CONSENT_DENIED in page
    assert "User said no" not in page
    assert browser.exchanged() == []

  async def test_a_handoff_is_claimed_once_and_only_on_its_own_origin(self, browser: Browser) -> None:
    handoff = await browser.handoff()
    assert STATE_REJECTED in html(await browser.visit(APP, handoff=handoff))
    assert "Anslutningen lyckades" in html(await browser.visit(BRAND, handoff=handoff))
    assert STATE_REJECTED in html(await browser.visit(BRAND, handoff=handoff))
    assert len(browser.exchanged()) == 1

  @pytest.mark.parametrize("who", ["signed out", "another user", "revoked"])
  async def test_nobody_but_the_initiator_finishes_and_the_flow_is_not_burned(self, browser: Browser, who: str) -> None:
    await forget(browser)
    handoff = await browser.handoff()
    if who == "signed out":
      browser.user_id = None
      response = await browser.visit(BRAND, handoff=handoff)
      assert response.status_code == 307
      assert response.headers["location"].startswith(f"{BRAND}/login?next=")
    elif who == "another user":
      browser.user_id = str(uuid4())
      assert FLOW_INITIATOR_MISMATCH_MESSAGE in html(await browser.visit(BRAND, handoff=handoff))
    else:
      await browser.doors.session.execute(text("DELETE FROM company_members WHERE company_id = :c"), {"c": browser.doors.company_id})
      assert "Behörighet saknas för företaget" in html(await browser.visit(BRAND, handoff=handoff))
    assert browser.exchanged() == []
    assert not await browser.connected()
    assert await peek_oauth_flow_handoff(browser.doors.session, handoff, BRAND, "skatteverket") is not None


class TestSingleHop:
  async def test_binds_and_exchanges_directly(self, browser: Browser) -> None:
    await forget(browser)
    response = await browser.visit(APP, state=await browser.flow(APP), code="code-1")
    assert "Anslutningen lyckades" in html(response)
    assert "default-src 'none'; script-src 'nonce-" in response.headers["content-security-policy"]
    assert await browser.connected()

  async def test_a_signed_out_completion_goes_to_login_before_the_state_is_spent(self, browser: Browser) -> None:
    state = await browser.flow(APP)
    browser.user_id = None
    response = await browser.visit(APP, state=state, code="code-1")
    assert (response.status_code, urlsplit(response.headers["location"]).path) == (307, "/login")
    assert await peek_oauth_flow_state(browser.doors.session, state, "skatteverket") is not None

  @pytest.mark.parametrize(
    ("error", "message"),
    [
      ("access_denied", CONSENT_DENIED),
      ("server_error", CONSENT_UNAVAILABLE),
      ("temporarily_unavailable", CONSENT_UNAVAILABLE),
      ("invalid_scope", CONSENT_FAILED),
    ],
  )
  async def test_shows_the_providers_error_in_our_words(self, browser: Browser, error: str, message: str) -> None:
    page = html(await browser.visit(APP, state=await browser.flow(APP), error=error))
    assert message in page
    assert "window.close()" not in page

  async def test_a_failed_exchange_never_prints_the_thrown_text(self, browser: Browser) -> None:
    browser.token_answer(answer("Edge Error 1104 | 191212121212", 502))
    page = html(await browser.visit(APP, state=await browser.flow(APP), code="code-1"))
    assert "Ett tekniskt fel uppstod när anslutningen till Skatteverket skulle slutföras." in page
    assert "Edge Error" not in page
    logged = browser.doors.logged()
    assert "token exchange failed" in logged
    assert "191212121212" not in logged
    assert browser.jobs == []

  async def test_a_timeout_says_the_time_ran_out(self, browser: Browser) -> None:
    browser.token_answer(FetchTimeoutError("Skatteverket token exchange", 8000))
    assert "Tidsgränsen mot Skatteverket överskreds" in html(await browser.visit(APP, state=await browser.flow(APP), code="code-1"))

  async def test_nothing_to_go_on_closes_the_tab(self, browser: Browser) -> None:
    page = html(await browser.visit(APP, state="only"))
    assert "Saknar auktoriseringskod" in page
    assert "window.close()" in page

  async def test_a_value_cannot_break_out_of_the_script(self, browser: Browser) -> None:
    page = html(await browser.visit(APP, state=await browser.flow(APP, "/x?a=</script><script>alert(1)"), code="code-1"))
    assert "</script><script>alert(1)" not in page


class TestSecondDelivery:
  async def test_lands_where_the_first_landed_without_spending_anything(self, browser: Browser) -> None:
    state = await browser.flow(APP)
    await browser.visit(APP, state=state, code="code-1")
    assert "Anslutningen lyckades" in html(await browser.visit(APP, state=state, code="code-1"))
    assert len(browser.exchanged()) == 1

  async def test_is_sent_from_the_registered_host_to_the_flows_origin_without_the_code(self, browser: Browser) -> None:
    state = await browser.flow(BRAND)
    first = await browser.visit(OAUTH_HOST, state=state, code="code-1")
    await browser.visit(BRAND, handoff=parse_qs(urlsplit(first.headers["location"]).query)["handoff"][0])
    second = await browser.visit(OAUTH_HOST, state=state, code="code-1")
    assert second.headers["location"] == f"{BRAND}{PATH}?replay={state}"
    assert "Anslutningen lyckades" in html(await browser.visit(BRAND, replay=state))
    assert STATE_REJECTED in html(await browser.visit(APP, replay=state))

  @pytest.mark.parametrize("who", ["signed out", "another user", "no connection"])
  async def test_everyone_else_gets_the_one_refusal(self, browser: Browser, who: str) -> None:
    state = await browser.flow(APP)
    await browser.visit(APP, state=state, code="code-1")
    if who == "no connection":
      await forget(browser)
      # The first delivery's time is up.
      browser.monkeypatch.setattr(callback, "REPLAY_WAIT_AFTER_USE_MS", -60_000)
    else:
      browser.user_id = None if who == "signed out" else str(await insert_user(browser.doors.session))
    page = html(await browser.visit(APP, state=state, code="code-1"))
    assert STATE_REJECTED in page
    assert browser.user_id is None or browser.user_id not in page

  async def test_waits_for_a_first_delivery_still_exchanging(self, browser: Browser) -> None:
    state = await browser.flow(APP)
    await browser.visit(APP, state=state, code="code-1")
    await forget(browser)

    async def stores_meanwhile(_seconds: float) -> None:
      await browser.doors.world.token(browser.doors.company_id)

    browser.monkeypatch.setattr(callback.asyncio, "sleep", stores_meanwhile)
    assert "Anslutningen lyckades" in html(await browser.visit(APP, state=state, code="code-1"))


class TestRefusals:
  @pytest.mark.parametrize("check", ["unknown", "expired"])
  async def test_name_the_check_in_the_log_and_never_the_state(self, browser: Browser, monkeypatch: pytest.MonkeyPatch, check: str) -> None:
    # Tests log errors only.
    monkeypatch.setattr(logger, "_should_log", lambda _level: True)
    state = await browser.flow(APP)
    if check == "expired":
      await browser.doors.session.execute(text("UPDATE oauth_flows SET expires_at = now() - interval '1 minute'"))
    else:
      state = "state-value-never-logged"
    assert STATE_REJECTED in html(await browser.visit(APP, state=state, code="code-1"))
    logged = browser.doors.logged()
    assert f'"check": "{check}"' in logged
    assert state not in logged


class TestTheWebAppsCall:
  async def test_reads_the_outcome_as_json(self, browser: Browser) -> None:
    outcome = await browser.web_call(BRAND, handoff=await browser.handoff())
    assert outcome == {"outcome": "success", "origin": BRAND, "fallback": "/settings/skatteverket?skv_connected=true", "close": True}

  async def test_reads_a_refusal_and_a_redirect_as_json(self, browser: Browser) -> None:
    refusal = await browser.web_call(APP, state="unknown", code="x")
    assert (refusal["outcome"], refusal["reason"], refusal["close"]) == ("error", STATE_REJECTED, True)
    browser.user_id = None
    assert (await browser.web_call(APP, state=await browser.flow(APP), code="x"))["redirect"].startswith(f"{APP}/login?next=")


class TestConnectorBranch:
  @pytest.fixture(autouse=True)
  def states(self, browser: Browser, monkeypatch: pytest.MonkeyPatch) -> None:
    payloads = {"cs-skv": {"svc": "skv", "ret": "https://egen.example/callback?keep=1&state=old", "st": "own-state"}, "cs-bank": {"svc": "bank"}}
    monkeypatch.setattr(callback.connect, "is_connector_state", lambda state: state in payloads)
    monkeypatch.setattr(callback.connect, "verify_connector_state", lambda state: {"ok": True, "payload": payloads[state]})

  async def test_sends_the_browser_home_with_the_code_and_its_own_state(self, browser: Browser) -> None:
    response = await browser.visit(APP, state="cs-skv", code="code-1")
    url = urlsplit(response.headers["location"])
    assert (response.status_code, url.netloc) == (307, "egen.example")
    assert parse_qs(url.query) == {"keep": ["1"], "code": ["code-1"], "state": ["own-state"], "connector_state": ["cs-skv"]}
    assert browser.exchanged() == []

  async def test_refuses_a_state_for_another_service(self, browser: Browser) -> None:
    assert (await browser.visit(APP, state="cs-bank", code="x")).headers["location"] == f"{APP}/?connector_error=wrong_service"


async def test_the_session_user_is_the_bearers(world: World, doors: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
  class Info:
    sub, email = world.user.auth0_sub, world.user.email

  async def signed_in(_request: Request) -> Any:
    return Info

  monkeypatch.setattr(route_context, "request_user", signed_in)
  assert await callback._Callback(make_request("GET", "/callback"), doors.session)._session_user_id() == doors.user_id
