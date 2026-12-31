"""Port of the token cache cases of src/lib/digital-mailboxes/__tests__/identifiers-and-tokens.test.ts, and of what provider_request
makes of an answer, which the TS left to the clients' tests."""

import asyncio
import math

import httpx
import pytest
from api.notifications.digital_mailboxes.http import DigitalMailboxApiError, IssuedToken, TokenCache, provider_download, provider_request, with_token
from api.tests.import_export.backup_wire import Wire, answer

pytestmark = pytest.mark.asyncio

URL = "https://provider.example/v1/thing"


class Issuer:
  def __init__(self, expires_in_seconds: float) -> None:
    self.expires_in_seconds = expires_in_seconds
    self.issued = 0

  async def __call__(self) -> IssuedToken:
    self.issued += 1
    token = f"t{self.issued}"
    await asyncio.sleep(0)
    return IssuedToken(token, self.expires_in_seconds)


async def test_shares_one_issuance_between_concurrent_callers_and_renews_before_expiry() -> None:
  now = 0.0
  issue = Issuer(120)
  cache = TokenCache(issue, lambda: now)
  assert await asyncio.gather(cache.get(), cache.get()) == ["t1", "t1"]
  assert issue.issued == 1
  now = 30_000
  assert await cache.get() == "t1"
  # Within the 60 s margin of the 120 s lifetime: a new token.
  now = 61_000
  assert await cache.get() == "t2"


async def test_a_token_without_a_usable_lifetime_is_kept_for_five_minutes_and_a_failed_issuance_is_not_kept() -> None:
  now = 0.0
  cache = TokenCache(Issuer(math.nan), lambda: now)
  await cache.get()
  now = 239_000
  assert await cache.get() == "t1"
  now = 241_000
  assert await cache.get() == "t2"

  answers: list[IssuedToken | Exception] = [DigitalMailboxApiError("billo", "network", "down"), IssuedToken("later", 900)]

  async def flaky() -> IssuedToken:
    given = answers.pop(0)
    if isinstance(given, Exception):
      raise given
    return given

  failing = TokenCache(flaky)
  with pytest.raises(DigitalMailboxApiError, match="down"):
    await failing.get()
  assert await failing.get() == "later"


async def test_retries_a_401_once_with_a_fresh_token_and_never_a_403() -> None:
  cache = TokenCache(Issuer(3600))
  tokens: list[str] = []

  async def expired_once(token: str) -> str:
    tokens.append(token)
    if len(tokens) == 1:
      raise DigitalMailboxApiError("kivra", "auth", "expired", 401)
    return "ok"

  assert await with_token(cache, expired_once) == "ok"
  assert tokens == ["t1", "t2"]

  refused: list[str] = []

  async def forbidden(token: str) -> str:
    refused.append(token)
    raise DigitalMailboxApiError("kivra", "auth", "scope", 403)

  with pytest.raises(DigitalMailboxApiError) as refusal:
    await with_token(cache, forbidden)
  assert refusal.value.status == 403
  assert len(refused) == 1


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
  return Wire(monkeypatch)


async def test_a_refusal_carries_its_kind_the_short_reason_and_the_providers_code_never_the_body(wire: Wire) -> None:
  for status, kind in ((401, "auth"), (403, "auth"), (404, "not_found"), (409, "conflict"), (422, "rejected"), (429, "rate_limited"), (503, "unavailable")):
    wire.answers(answer({"title": " Already there ", "detail": "x", "errorCode": 13, "ssn": "195001182046"}, status))
    with pytest.raises(DigitalMailboxApiError) as refused:
      await provider_request("billo", method="POST", url=URL, json={"a": "ö"}, description="thing")
    error = refused.value
    assert (error.kind, error.status, error.provider_code, str(error)) == (kind, status, "13", f"thing answered {status}: Already there")
  assert wire.requests[0].content == '{"a":"ö"}'.encode()
  assert wire.requests[0].headers["content-type"] == "application/json"


async def test_an_answer_that_is_not_json_is_none_and_no_answer_is_a_network_error(wire: Wire) -> None:
  wire.answers(httpx.Response(200, content=b"<html>"), httpx.Response(204), httpx.ConnectError("refused"), httpx.Response(302, headers={"location": URL}))
  for _ in range(2):
    answered = await provider_request("billo", method="GET", url=URL, description="thing")
    assert (answered.json, answered.fields) == (None, {})
  for _ in range(2):
    with pytest.raises(DigitalMailboxApiError, match="^thing: ") as failed:
      await provider_request("billo", method="GET", url=URL, description="thing")
    assert failed.value.kind == "network"


async def test_a_download_answers_the_bytes_and_their_type_or_the_refusal(wire: Wire) -> None:
  wire.answers(httpx.Response(200, content=b"%PDF", headers={"content-type": "application/pdf"}), httpx.Response(404))
  assert await provider_download("kivra", URL, {"authorization": "Bearer t"}, "part") == (b"%PDF", "application/pdf")
  with pytest.raises(DigitalMailboxApiError, match="part answered 404") as refused:
    await provider_download("kivra", URL, {}, "part")
  assert refused.value.kind == "not_found"
