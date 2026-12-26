"""Port of src/extensions/general/skatteverket/__tests__/oauth-callback.test.ts on real oauth_flows rows: both hops, the initiator
binding, the refusals and the second delivery. The TS mocked the flow store, the token store and the exchange; here only
Skatteverket's token endpoint is faked."""

import json
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit
from uuid import uuid4

import pytest
from api.auth.oauth_flow_binding import FLOW_INITIATOR_MISMATCH_MESSAGE
from api.auth.oauth_flows import (
  OAuthFlow,
  consume_oauth_flow_handoff,
  consume_oauth_flow_state,
  create_oauth_flow,
  mint_oauth_flow_handoff,
  new_oauth_flow_id,
  peek_oauth_flow_handoff,
  peek_oauth_flow_state,
)
from api.common import logger, route_context
from api.common.fetch_with_timeout import FetchTimeoutError
from api.skatteverket import oauth_callback as callback
from api.skatteverket.connect_routes import CALLBACK_PATH
from api.skatteverket.oauth_callback import CONNECT_FAILED, CONSENT_DENIED, CONSENT_FAILED, CONSENT_UNAVAILABLE, STATE_REJECTED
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

  async def flow(self, origin: str, return_to: str | None = "/settings/skatteverket", connector_state: str | None = None, *, user_id: str | None = None) -> str:
    state = new_oauth_flow_id()
    await create_oauth_flow(
      self.doors.session,
      id=state,
      kind="skatteverket",
      company_id=self.doors.company_id,
      user_id=user_id or self.doors.user_id,
      origin=origin,
      redirect_uri=f"{OAUTH_HOST}{PATH}",
      code_verifier="pkce-v",
      connector_state=connector_state,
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

  async def test_an_app_user_is_handed_to_the_app_the_same_way(self, browser: Browser) -> None:
    first = await browser.visit(OAUTH_HOST, state=await browser.flow(APP), code="code-1")
    assert (first.status_code, first.headers["location"].split("?")[0]) == (302, f"{APP}{PATH}")
    assert browser.exchanged() == []

  async def test_a_handoff_that_cannot_be_minted_answers_our_own_page(self, browser: Browser, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_: Any, **__: Any) -> str:
      raise RuntimeError("Failed to mint OAuth handoff: boom")

    monkeypatch.setattr(callback, "mint_oauth_flow_handoff", broken)
    page = html(await browser.visit(OAUTH_HOST, state=await browser.flow(BRAND), code="code-1"))
    # The flow is known by now: its own origin hears it, and the tab stays open with the reason.
    assert "tekniskt fel" in page
    assert f'"{BRAND}"' in page
    assert "window.close()" not in page
    assert "boom" not in page

  async def test_an_unknown_state_answers_to_the_app_and_never_to_the_requests_host(self, browser: Browser) -> None:
    page = html(await browser.visit(OAUTH_HOST, state="wrong-state", code="code-1"))
    assert STATE_REJECTED in page
    assert "window.close()" in page
    assert f'"{APP}"' in page
    assert OAUTH_HOST not in page

  async def test_hop_two_speaks_to_the_flows_origin_only(self, browser: Browser) -> None:
    page = html(await browser.visit(BRAND, handoff=await browser.handoff()))
    assert f"postMessage({{ type: 'skatteverket-oauth-success' }}, \"{BRAND}\")" in page
    assert "window.close()" in page
    assert APP not in page

  async def test_the_connector_state_goes_from_the_row_to_the_broker(self, browser: Browser) -> None:
    through_the_connector(browser)
    browser.token_answer(answer({"data": {"access_token": "a", "refresh_token": "r", "expires_in": 3600, "scope": "agd"}}))
    first = await browser.visit(OAUTH_HOST, state=await browser.flow(BRAND, connector_state="signed-cs"), code="code-1")
    done = await browser.visit(BRAND, handoff=parse_qs(urlsplit(first.headers["location"]).query)["handoff"][0])
    assert "Anslutningen lyckades" in html(done)
    [sent] = browser.doors.skv.to("/token")
    assert json.loads(sent.body or "")["connector_state"] == "signed-cs"

  async def test_a_handoffs_own_text_is_never_printed(self, browser: Browser) -> None:
    session, state = browser.doors.session, await browser.flow(BRAND)
    flow = await consume_oauth_flow_state(session, state, "skatteverket")
    assert flow is not None
    handoff = await mint_oauth_flow_handoff(session, flow, provider_error="invalid_request: redirect_uri mismatch")
    page = html(await browser.visit(BRAND, handoff=handoff))
    assert CONSENT_FAILED in page
    assert "redirect_uri" not in page
    assert browser.exchanged() == []

  async def test_signing_in_returns_to_the_same_handoff(self, browser: Browser) -> None:
    handoff = await browser.handoff()
    browser.user_id = None
    location = urlsplit((await browser.visit(BRAND, handoff=handoff)).headers["location"])
    assert parse_qs(location.query)["next"] == [f"{CALLBACK_PATH}?handoff={handoff}"]

  async def test_a_handoff_claimed_meanwhile_is_refused(self, browser: Browser, monkeypatch: pytest.MonkeyPatch) -> None:
    handoff = await browser.handoff()

    async def claimed_meanwhile(_callback: Any) -> str | None:
      await consume_oauth_flow_handoff(browser.doors.session, handoff, BRAND, "skatteverket")
      return browser.user_id

    monkeypatch.setattr(callback._Callback, "_session_user_id", claimed_meanwhile)
    page = html(await browser.visit(BRAND, handoff=handoff))
    assert STATE_REJECTED in page
    assert "window.close()" in page
    assert browser.exchanged() == []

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


def through_the_connector(browser: Browser) -> None:
  """An instance without a client of its own, connected through the broker."""
  browser.doors.world.configure(
    SKATTEVERKET_OAUTH2_CLIENT_ID="",
    SKATTEVERKET_APIGW_CLIENT_ID="",
    CONNECT_SKV_CANARY_COMPANIES="",
    CONNECTOR_KEY="gnubok_ck_test",
    CONNECT_URL="https://app.hosted.example",
  )


class TestAFailedConnection:
  """What goes wrong after the claim is told on the flow's own origin, in our words, and the tab stays open."""

  async def test_a_failed_exchange_tells_the_opener_and_the_settings_page(self, browser: Browser) -> None:
    handoff = await browser.handoff()
    browser.token_answer(answer("exchange boom", 500))
    page = html(await browser.visit(BRAND, handoff=handoff))
    assert f'"{BRAND}/settings/skatteverket?skv_error={quote(CONNECT_FAILED)}"' in page
    assert "window.close()" not in page
    assert "exchange boom" not in page
    assert f'"{browser.doors.company_id}"' in browser.doors.logged()
    assert browser.jobs == []

  async def test_an_upstream_error_page_from_the_token_store_stays_in_the_log(self, browser: Browser, monkeypatch: pytest.MonkeyPatch) -> None:
    """crm#1944: the page showed the database host and the edge's request id."""

    async def broken(*_: Any) -> str:
      raise RuntimeError("Failed to clear existing tokens: Edge Error 1104 Script not found | db-host.example.co | Ray ID: abc123")

    monkeypatch.setattr(callback, "store_tokens", broken)
    page = html(await browser.visit(BRAND, handoff=await browser.handoff()))
    assert json.dumps(CONNECT_FAILED, ensure_ascii=False) in page
    assert quote(CONNECT_FAILED) in page
    assert not [leak for leak in ("Failed to clear", "Edge Error", "db-host.example.co", "Ray ID") if leak in page]
    logged = browser.doors.logged()
    assert "token exchange failed" in logged
    assert "Failed to clear existing tokens" in logged
    assert browser.jobs == []

  async def test_a_thrown_sentence_written_for_the_person_is_kept(self, browser: Browser) -> None:
    handoff = await browser.handoff()
    # The flow was started before the instance went through the connector.
    through_the_connector(browser)
    page = html(await browser.visit(BRAND, handoff=handoff))
    assert "connector_state saknas: anslutningsflödet startades inte via connectorn. Starta om anslutningen." in page
    assert browser.exchanged() == []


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
    assert error not in page

  async def test_the_script_carries_the_proxys_nonce(self, browser: Browser) -> None:
    nonce = "cHJveHktbm9uY2UtMTIzNDU2Nzg="
    request = browser.request(APP, {"state": await browser.flow(APP), "code": "code-1"}, {"x-nonce": nonce})
    response = await callback.oauth_callback(request)
    assert f"script-src 'nonce-{nonce}'" in response.headers["content-security-policy"]
    assert f'<script nonce="{nonce}">' in html(response)

  async def test_finishes_behind_a_proxy_that_rewrites_the_host(self, browser: Browser) -> None:
    """nginx's defaults: the app sees http://127.0.0.1:3000 on every hop, the flow holds the configured origin."""
    inside = "http://127.0.0.1:3000"
    first = await browser.visit(inside, state=await browser.flow(APP), code="code-1")
    location = urlsplit(first.headers["location"])
    assert (first.status_code, f"{location.scheme}://{location.netloc}") == (302, APP)
    assert "Anslutningen lyckades" in html(await browser.visit(inside, handoff=parse_qs(location.query)["handoff"][0]))

  async def test_a_proxy_that_reports_http_is_still_the_same_hop(self, browser: Browser) -> None:
    request = browser.request(APP, {"state": await browser.flow(APP), "code": "code-1"})
    request.scope["scheme"] = "http"
    assert "Anslutningen lyckades" in html(await callback.oauth_callback(request))

  async def test_another_user_is_refused_and_the_state_left_for_its_initiator(self, browser: Browser) -> None:
    state = await browser.flow(APP)
    browser.user_id = str(uuid4())
    assert FLOW_INITIATOR_MISMATCH_MESSAGE in html(await browser.visit(APP, state=state, code="code-1"))
    assert await peek_oauth_flow_state(browser.doors.session, state, "skatteverket") is not None
    assert browser.exchanged() == []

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

  @pytest.mark.parametrize(
    ("who", "check"),
    [
      ("signed out", "signed_out"),
      ("another user", "other_user"),
      ("no longer a member", "not_member"),
      ("no connection", "not_connected"),
      ("a connection older than the flow", "not_connected"),
    ],
  )
  async def test_everyone_else_gets_the_one_refusal(self, browser: Browser, monkeypatch: pytest.MonkeyPatch, who: str, check: str) -> None:
    monkeypatch.setattr(logger, "_should_log", lambda _level: True)
    state = await browser.flow(APP)
    await browser.visit(APP, state=state, code="code-1")
    if who == "no connection":
      await forget(browser)
      # The first delivery's time is up.
      browser.monkeypatch.setattr(callback, "REPLAY_WAIT_AFTER_USE_MS", -60_000)
    elif who == "a connection older than the flow":
      browser.monkeypatch.setattr(callback, "REPLAY_WAIT_AFTER_USE_MS", -60_000)
      await browser.doors.session.execute(text("UPDATE skatteverket_tokens SET created_at = created_at - interval '1 hour'"))
    elif who == "no longer a member":
      await browser.doors.session.execute(text("DELETE FROM company_members WHERE company_id = :c"), {"c": browser.doors.company_id})
    else:
      browser.user_id = None if who == "signed out" else str(await insert_user(browser.doors.session))
    page = html(await browser.visit(APP, state=state, code="code-1"))
    assert STATE_REJECTED in page
    assert "window.close()" in page
    # Nothing about the flow: neither the mismatch sentence nor its landing page.
    assert FLOW_INITIATOR_MISMATCH_MESSAGE not in page
    assert "/settings/skatteverket" not in page
    assert f'"replay": "{check}"' in browser.doors.logged()
    # Past the first delivery's time: one look, no waiting.
    assert browser.slept == 0
    assert len(browser.exchanged()) == 1

  async def test_a_delivery_that_lost_the_consume_is_a_second_one(self, browser: Browser, monkeypatch: pytest.MonkeyPatch) -> None:
    async def lost(*args: Any) -> OAuthFlow | None:
      await consume_oauth_flow_state(*args)
      return await consume_oauth_flow_state(*args)

    monkeypatch.setattr(callback, "consume_oauth_flow_state", lost)
    state = await browser.flow(BRAND)
    response = await browser.visit(OAUTH_HOST, state=state, code="code-1")
    assert (response.status_code, response.headers["location"]) == (302, f"{BRAND}{PATH}?replay={state}")

  @pytest.mark.parametrize("status", ["unknown", "expired", "live"])
  async def test_a_bounce_whose_state_was_never_spent_is_refused(self, browser: Browser, status: str) -> None:
    state = await browser.flow(BRAND)
    if status == "expired":
      await browser.doors.session.execute(text("UPDATE oauth_flows SET expires_at = now() - interval '1 minute'"))
    assert STATE_REJECTED in html(await browser.visit(BRAND, replay="unknown" if status == "unknown" else state))
    assert browser.exchanged() == []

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

  async def test_a_live_state_the_peek_refused_is_a_failed_lookup(self, browser: Browser, monkeypatch: pytest.MonkeyPatch) -> None:
    async def nothing(*_: Any) -> None:
      return None

    monkeypatch.setattr(logger, "_should_log", lambda _level: True)
    monkeypatch.setattr(callback, "peek_oauth_flow_state", nothing)
    await browser.visit(APP, state=await browser.flow(APP), code="code-1")
    assert '"check": "lookup_failed"' in browser.doors.logged()

  @pytest.mark.parametrize("check", ["handoff_expired", "handoff_unknown", "handoff_wrong_origin"])
  async def test_name_the_handoffs_check_and_never_the_handoff(self, browser: Browser, monkeypatch: pytest.MonkeyPatch, check: str) -> None:
    monkeypatch.setattr(logger, "_should_log", lambda _level: True)
    handoff = "handoff-value-never-logged" if check == "handoff_unknown" else await browser.handoff(BRAND)
    if check == "handoff_expired":
      await browser.doors.session.execute(text("UPDATE oauth_flows SET handoff_expires_at = now() - interval '1 minute'"))
    page = html(await browser.visit(APP if check == "handoff_wrong_origin" else BRAND, handoff=handoff))
    assert STATE_REJECTED in page
    assert "window.close()" in page
    logged = browser.doors.logged()
    assert f'"check": "{check}"' in logged
    assert handoff not in logged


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
