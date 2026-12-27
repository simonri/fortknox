"""Port of src/extensions/general/skatteverket/__tests__/api-client.test.ts: refusals, gateway credentials, system mode, the refresh
races and the rate limit. The other process of a race writes the real token row."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from api.settings import Environment
from api.skatteverket import api_client
from api.skatteverket.api_client import SYSTEM_AUTH, SkatteverketAuthError, SkvUnauditedRegisterCall, is_apigw_client_refusal, skv_request_with_auth
from api.skatteverket.auth_error import StoredTokenVersion, TokenRow
from api.skatteverket.ombud_client import get_ombud_role_descriptions, list_ombud_grants
from api.skatteverket.token_store import delete_tokens
from api.tests.skatteverket.transport import Line

pytestmark = pytest.mark.asyncio

enforce_rate_limit = api_client._enforce_rate_limit  # the world replaces it

NOT_AUTHORIZED = '{"error": "The required scopes are not authorized"}'
CLIENT_REFUSED = '{\n  "error": "Invalid client id or secret"\n}'
ENFORCEMENT = {"WWW-Authenticate": "Client-ID-Enforcement"}
AGD = "https://api.skatteverket.se/arbetsgivardeklaration"


@pytest_asyncio.fixture(autouse=True)
async def stored(line: Line) -> str:
  return await line.store()


class TestErrorMapping:
  async def test_an_empty_401_is_a_missing_subscription(self, line: Line) -> None:
    line.answers(401)
    refused = await line.refusal()
    assert refused.code == "ACCESS_DENIED"
    assert "prenumeration" in refused.message and "Utvecklarportalen" in refused.message

  async def test_a_401_with_a_body_is_session_expired_naming_the_token_and_leaking_nothing(self, line: Line, stored: str) -> None:
    line.answers(401, "token expired")
    refused = await line.refusal()
    assert (refused.code, refused.message) == ("SESSION_EXPIRED", "Sessionen har gått ut. Logga in med BankID igen.")
    assert refused.token_row == TokenRow(line.user_id, StoredTokenVersion(stored, 0))

  async def test_a_revoked_token_is_cleared(self, line: Line) -> None:
    line.answers(401, '{"error":"Token has been revoked."}')
    refused = await line.refusal()
    assert refused.code == "TOKEN_REVOKED"
    assert "återkallat" in refused.message
    assert await line.world.token_row(line.company_id) is None

  async def test_a_revoked_token_leaves_one_stored_meanwhile(self, line: Line) -> None:
    newer: list[str] = []

    async def replaced(_call: Any) -> httpx.Response:
      newer.append(await line.store("newer"))
      return httpx.Response(401, text='{"error":"Token has been revoked."}')

    line.world.skv.on("", replaced)
    assert (await line.refusal()).code == "TOKEN_REVOKED"
    row = await line.world.token_row(line.company_id)
    assert row is not None and [str(row["id"])] == newer

  async def test_insufficient_scope_in_the_challenge_header_is_missing_scope(self, line: Line) -> None:
    line.answers(401, "", {"WWW-Authenticate": 'Bearer error="insufficient_scope", scope="agd"'})
    assert (await line.refusal()).code == "MISSING_SCOPE"

  async def test_a_403_about_behorighet(self, line: Line) -> None:
    line.answers(403, "Behörighet saknas för aktören")
    assert (await line.refusal()).code == "BEHORIGHET_SAKNAS"

  async def test_felkod_6_is_behorighet_too(self, line: Line) -> None:
    line.answers(403, '{\n  "felkod": 6,\n  "felmeddelande": "Auktorisation saknas"\n}')
    refused = await line.refusal()
    assert refused.code == "BEHORIGHET_SAKNAS"
    assert "firmatecknare" in refused.message

  async def test_the_gateways_scope_contract_is_access_denied_not_missing_scope(self, line: Line) -> None:
    # MISSING_SCOPE is a reconsent code: every reconnect would flag the row again (#1155).
    line.answers(403, NOT_AUTHORIZED)
    refused = await line.refusal()
    assert refused.code == "ACCESS_DENIED"
    assert "Utvecklarportalen" in refused.message

  async def test_the_gateways_403_names_both_causes_and_the_refused_service(self, line: Line) -> None:
    line.answers(403, NOT_AUTHORIZED)
    path = "/arbetsgivare/165560000000/redovisningsperioder/202608/kvittenser"
    message = (await line.refusal(path=path, base_url=f"{AGD}/hanteraredovisningsperiod/v1")).message
    for named in ("prenumeration", "scope", '"arbetsgivardeklaration/hanteraredovisningsperiod/v1"'):
      assert named in message

  @pytest.mark.parametrize(
    "body",
    [
      # Skatteverket's AGI service description v1.7, 4.1.2.2.
      '{"error":"invalid_scope","description":"The required scope agd has been requested for that access token."}',
      "The required scope agd has been requested for that access token.",
    ],
    ids=["with the code", "the sentence alone"],
  )
  async def test_a_tokens_scope_rejection_is_missing_scope(self, line: Line, body: str) -> None:
    line.answers(403, body)
    assert (await line.refusal()).code == "MISSING_SCOPE"

  async def test_the_scope_contract_on_a_401_wins_over_an_oauth_challenge(self, line: Line) -> None:
    line.answers(401, NOT_AUTHORIZED, {"WWW-Authenticate": 'Bearer error="invalid_scope"'})
    refused = await line.refusal(base_url=f"{AGD}/inlamning/v1")
    assert refused.code == "ACCESS_DENIED"
    for named in ("prenumeration", "scope", '"arbetsgivardeklaration/inlamning/v1"'):
      assert named in refused.message

  async def test_client_id_enforcement_is_tagged(self, line: Line) -> None:
    line.world.configure(SKATTEVERKET_API_BASE_URL=f"{AGD}/hanteraredovisningsperiod/v1")
    line.answers(401, CLIENT_REFUSED, ENFORCEMENT)
    refused = await line.refusal()
    assert (refused.code, refused.detail) == ("ACCESS_DENIED", "APIGW_CLIENT_REFUSED")
    assert is_apigw_client_refusal(refused)
    assert "arbetsgivardeklaration/hanteraredovisningsperiod/v1" in refused.message

  async def test_client_id_enforcement_is_tagged_from_the_header_alone(self, line: Line) -> None:
    line.answers(401, "", ENFORCEMENT)
    assert is_apigw_client_refusal(await line.refusal())

  async def test_the_other_access_denied_causes_are_not_tagged(self, line: Line) -> None:
    for status, body in ((401, ""), (403, NOT_AUTHORIZED), (403, "Forbidden")):
      line.answers(status, body)
      refused = await line.refusal()
      assert refused.code == "ACCESS_DENIED"
      assert not is_apigw_client_refusal(refused)
    assert not is_apigw_client_refusal(RuntimeError("boom"))

  async def test_a_generic_403_is_access_denied(self, line: Line) -> None:
    line.answers(403, "Forbidden")
    refused = await line.refusal()
    assert (refused.code, refused.message) == ("ACCESS_DENIED", "Åtkomst nekad av Skatteverket (403). Kontakta support om problemet kvarstår.")

  async def test_a_429_is_rate_limited(self, line: Line) -> None:
    line.answers(429)
    refused = await line.refusal()
    assert (refused.code, refused.message) == (
      "RATE_LIMITED",
      "Skatteverket är överbelastat eller har strypt anropen. Försök igen om en stund.",
    )

  async def test_a_5xx_is_the_callers_to_retry(self, line: Line) -> None:
    line.answers(503, "Service Unavailable")
    assert (await line.request()).status_code == 503

  async def test_answers_the_response(self, line: Line) -> None:
    line.answers(200, {"ok": True})
    response = await line.request()
    assert (response.status_code, response.json()) == (200, {"ok": True})

  async def test_the_error_carries_its_code(self) -> None:
    assert SkatteverketAuthError("msg", "TOKEN_CORRUPTED").code == "TOKEN_CORRUPTED"
    assert SkatteverketAuthError("msg", "RATE_LIMITED").code == "RATE_LIMITED"


class TestDirectPath:
  async def test_refuses_redirects_so_the_secrets_are_never_resent(self, line: Line) -> None:
    line.answers(200, {})
    await line.request()
    assert line.headers["Client_Secret"] == "gw-secret"
    assert line.sent[0][1]["redirect"] == "error"

  async def test_refuses_a_plaintext_base_url_before_anything_leaves(self, line: Line) -> None:
    line.world.configure(SKATTEVERKET_API_BASE_URL="http://api.test.example/x")
    with pytest.raises(ValueError, match="must be https"):
      await line.request()
    assert line.sent == []

  async def test_refuses_a_services_plaintext_base_url(self, line: Line) -> None:
    with pytest.raises(ValueError, match="must be https"):
      await line.request(path="/saldo", base_url="http://api.test.example/beskattning/skattekonto/v2")
    assert line.sent == []

  async def test_sends_to_an_https_base_url(self, line: Line) -> None:
    line.answers(200, {})
    await line.request()
    assert line.sent[0][0] == "https://api.test.example/x/x"

  async def test_accepts_a_localhost_mock_outside_production_only(self, line: Line, monkeypatch: pytest.MonkeyPatch) -> None:
    line.world.configure(SKATTEVERKET_API_BASE_URL="http://localhost:4010/x")
    line.answers(200, {})
    await line.request()
    assert line.sent[0][0] == "http://localhost:4010/x/x"

    monkeypatch.setattr(api_client.settings, "ENV", Environment.production)
    with pytest.raises(ValueError, match="must be https"):
      await line.request()
    assert len(line.sent) == 1


class TestSystemMode:
  @pytest_asyncio.fixture(autouse=True)
  async def system(self, line: Line) -> None:
    line.world.system_auth("on")

  async def test_sends_the_system_token(self, line: Line) -> None:
    line.answers(200, {"ok": True})
    assert (await line.request(SYSTEM_AUTH)).status_code == 200
    assert line.headers["Authorization"] == "Bearer stub-system-token"

  async def test_carries_the_system_applications_own_gateway_pair(self, line: Line) -> None:
    line.world.configure(SKATTEVERKET_SYSTEM_APIGW_CLIENT_ID="sys-gw-id", SKATTEVERKET_SYSTEM_APIGW_CLIENT_SECRET="sys-gw-secret")
    line.answers(200, {})
    await line.request(SYSTEM_AUTH)
    assert (line.headers["Client_Id"], line.headers["Client_Secret"]) == ("sys-gw-id", "sys-gw-secret")

  async def test_a_lone_system_id_falls_back_to_the_shared_pair(self, line: Line) -> None:
    line.world.configure(SKATTEVERKET_SYSTEM_APIGW_CLIENT_ID="sys-gw-id")
    line.answers(200, {})
    await line.request(SYSTEM_AUTH)
    assert (line.headers["Client_Id"], line.headers["Client_Secret"]) == ("gw-id", "gw-secret")

  async def test_user_calls_keep_the_shared_pair(self, line: Line) -> None:
    line.world.configure(SKATTEVERKET_SYSTEM_APIGW_CLIENT_ID="sys-gw-id", SKATTEVERKET_SYSTEM_APIGW_CLIENT_SECRET="sys-gw-secret")
    line.answers(200, {})
    await line.request()
    assert (line.headers["Client_Id"], line.headers["Client_Secret"]) == ("gw-id", "gw-secret")

  @pytest.mark.parametrize(
    ("status", "body", "headers", "code", "tagged"),
    [
      (401, '{"error":"Token has been revoked."}', None, "SYSTEM_AUTH_FAILED", False),
      # The gateway never looked at the bearer: the tag stops a caller from trying the other credential.
      (401, CLIENT_REFUSED, ENFORCEMENT, "SYSTEM_AUTH_FAILED", True),
      (403, "Forbidden", None, "OMBUD_GRANT_MISSING", False),
    ],
    ids=["a revoked token", "client id enforcement", "no grant"],
  )
  async def test_a_refusal_never_touches_the_user_token(
    self, line: Line, stored: str, status: int, body: str, headers: dict[str, str] | None, code: str, tagged: bool
  ) -> None:
    line.answers(status, body, headers)
    refused = await line.system_refusal()
    assert (refused.code, is_apigw_client_refusal(refused), refused.token_row) == (code, tagged, None)
    row = await line.world.token_row(line.company_id)
    assert row is not None and (str(row["id"]), row["status"]) == (stored, "active")

  async def test_invalid_scope_is_configuration_not_a_missing_grant(self, line: Line) -> None:
    line.answers(403, '{"error":"invalid_scope"}')
    refused = await line.system_refusal()
    assert refused.code == "SYSTEM_AUTH_FAILED"
    assert "SKATTEVERKET_SYSTEM_SCOPES" in refused.message

  async def test_the_gateways_scope_contract_names_both_knobs(self, line: Line) -> None:
    line.answers(403, NOT_AUTHORIZED)
    refused = await line.system_refusal()
    assert refused.code == "SYSTEM_AUTH_FAILED"
    assert "prenumeration" in refused.message and "SKATTEVERKET_SYSTEM_SCOPES" in refused.message

  async def test_unconfigured_system_auth_fails_before_any_call(self, line: Line) -> None:
    line.world.system_auth("off")
    assert (await line.system_refusal()).code == "SYSTEM_AUTH_FAILED"
    assert line.sent == []

  async def test_the_registers_gets_carry_a_content_type(self, line: Line) -> None:
    # Ombudshantering answers a GET without one with 400.
    line.answers(200, "[]")
    await get_ombud_role_descriptions(line.session)
    assert (line.headers["Accept"], line.headers["Content-Type"]) == ("application/json", "application/json")
    await list_ombud_grants(line.session, "ombud_register")
    assert (line.headers["Accept"], line.headers["Content-Type"]) == ("application/json", "application/json")
    assert len(line.sent) == 2

  async def test_the_other_services_gets_carry_none(self, line: Line) -> None:
    line.answers(200, {})
    await line.request(SYSTEM_AUTH)
    assert not {"Content-Type", "Accept"} & line.headers.keys()


async def overnight(line: Line) -> str:
  """Stored longer ago than a refresh token has ever been seen working: nobody can have refreshed it."""
  return await line.store("stale", "dead-refresh", expires_in=timedelta(hours=-2), refresh_count=1, stored_ago=timedelta(hours=3))


class TestDeadRefreshToken:
  @pytest.mark.parametrize(
    ("status", "body"),
    [
      (404, '{\n  "error":"id_not_found",\n  "error_description":"The refresh token is not found"\n}\n'),
      (400, '{\n  "error":"access_denied",\n  "error_description":"Refresh Token status is expired"\n}\n'),
      (400, '{"error": "invalid_grant"}'),
    ],
    ids=["id_not_found", "status is expired", "invalid_grant"],
  )
  async def test_every_dialect_is_session_expired(self, line: Line, status: int, body: str) -> None:
    await overnight(line)
    line.refresh_answers(status, body)
    refused = await line.refusal()
    assert (refused.code, refused.message) == ("SESSION_EXPIRED", "Sessionen har gått ut. Logga in med BankID igen.")

  @pytest.mark.parametrize(("status", "body", "words"), [(400, '{"error":"invalid_client"}', "invalid_client"), (500, "upstream unavailable", "500")])
  async def test_other_failures_stay_raw_errors(self, line: Line, status: int, body: str, words: str) -> None:
    # invalid_client is our own credentials: a reconnect cannot fix it.
    await overnight(line)
    line.refresh_answers(status, body)
    with pytest.raises(RuntimeError, match=words):
      await line.request()


class TestRefreshRace:
  """Skatteverket rotates the refresh token on first use, so the second process to refresh is told its copy is dead while the
  connection lives on under the token the first one stored."""

  DEAD = (400, '{"error": "invalid_grant"}')

  @pytest.fixture(autouse=True)
  def short_wait(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_client, "REFRESH_RACE_RECHECK_MS", 1)

  async def raced(self, line: Line, stored_ago: timedelta = timedelta(minutes=61)) -> str:
    return await line.store("stale", "dead-refresh", expires_in=timedelta(minutes=-1), refresh_count=1, stored_ago=stored_ago)

  async def test_uses_the_token_the_other_process_stored(self, line: Line) -> None:
    await self.raced(line)
    line.answers(200, {})
    winner: list[str] = []

    async def win() -> None:
      winner.append(await line.store("winner-access", "rotated-refresh", refresh_count=2))

    line.refresh_answers(*self.DEAD, then=win)
    assert (await line.request()).status_code == 200
    assert line.headers["Authorization"] == "Bearer winner-access"
    row = await line.world.token_row(line.company_id)
    assert row is not None and [str(row["id"])] == winner

  async def test_waits_out_the_other_process_while_its_row_is_being_replaced(self, line: Line) -> None:
    await self.raced(line)
    line.answers(200, {})
    line.refresh_answers(*self.DEAD, then=lambda: delete_tokens(line.session, line.user_id, line.company_id))
    line.before_read[4] = lambda: line.store("winner-access", "rotated-refresh", refresh_count=2)
    await line.request()
    assert line.headers["Authorization"] == "Bearer winner-access"

  async def test_is_session_expired_naming_the_token_when_nobody_stored_a_newer(self, line: Line) -> None:
    row_id = await self.raced(line)
    line.refresh_answers(*self.DEAD)
    refused = await line.refusal()
    assert refused.code == "SESSION_EXPIRED"
    assert refused.token_row == TokenRow(line.user_id, StoredTokenVersion(row_id, 1))
    assert line.reads == 4

  async def test_does_not_look_twice_for_a_session_left_overnight(self, line: Line) -> None:
    await overnight(line)
    line.refresh_answers(*self.DEAD)
    assert (await line.refusal()).code == "SESSION_EXPIRED"
    assert line.reads == 3

  async def test_still_looks_twice_at_ninety_minutes(self, line: Line) -> None:
    # Past the documented 65 minutes, inside the two hours a refresh token has been seen working.
    await self.raced(line, timedelta(minutes=90))
    line.answers(200, {})
    line.refresh_answers(*self.DEAD)
    line.before_read[4] = lambda: line.store("winner-access", "rotated-refresh", refresh_count=2)
    await line.request()
    assert line.headers["Authorization"] == "Bearer winner-access"

  async def test_names_the_token_it_stored_when_the_call_after_its_refresh_is_refused(self, line: Line) -> None:
    refreshed_away = await self.raced(line)
    line.answers(401, "token expired")
    line.refresh_answers(200, '{"access_token":"fresh-access","refresh_token":"fresh-refresh","expires_in":3600}')
    refused = await line.refusal()
    row = await line.world.token_row(line.company_id)
    assert row is not None and str(row["id"]) != refreshed_away
    assert refused.code == "SESSION_EXPIRED"
    assert refused.token_row == TokenRow(line.user_id, StoredTokenVersion(str(row["id"]), 2))
    assert line.headers["Authorization"] == "Bearer fresh-access"

  async def test_keeps_the_verdict_when_the_stored_token_cannot_be_read_again(self, line: Line) -> None:
    row_id = await self.raced(line)

    async def reset() -> None:
      raise ConnectionError("connection reset")

    line.refresh_answers(*self.DEAD)
    line.before_read[3] = reset
    refused = await line.refusal()
    assert refused.code == "SESSION_EXPIRED"
    assert refused.token_row == TokenRow(line.user_id, StoredTokenVersion(row_id, 1))


class TestRateLimit:
  async def test_spaces_concurrent_calls_250_ms_apart(self, line: Line, monkeypatch: pytest.MonkeyPatch) -> None:
    line.world.system_auth("on")
    line.answers(200, {})
    waited: list[tuple[float, int]] = []

    async def sleep(seconds: float) -> None:
      waited.append((seconds, len(line.sent)))

    monkeypatch.setattr(api_client, "_enforce_rate_limit", enforce_rate_limit)
    monkeypatch.setattr(api_client, "_next_request_slot_at", 0.0)
    monkeypatch.setattr(api_client, "_now_ms", lambda: 1_000_000.0)
    monkeypatch.setattr(api_client, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": sleep}))

    register = SkvUnauditedRegisterCall("roller")
    await asyncio.gather(*(skv_request_with_auth(line.session, SYSTEM_AUTH, "GET", "/x", register) for _ in range(4)))
    # Each waits for its own slot, before it sends: the clock stands still, so the first leaves at once.
    assert waited == [(0.25, 1), (0.5, 2), (0.75, 3)]
    assert len(line.sent) == 4
