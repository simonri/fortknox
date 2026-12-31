"""Billo's HTTP, for the digital mailbox tests: the real fetch, answered by a responder that sees the request. Synthetic data only:
Kivra's sandbox test company number, a personnummer from Skatteverket's published test list, and a phone number from PTS's range for
fiction."""

import base64
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from api.common import fetch as fetch_module
from api.notifications.digital_mailboxes.billo import BILLO_HOSTS

ORG = "4420059208"
VAT = "SE442005920801"
PNR = "195001182046"
PHONE = "+46701740605"
HOSTS = BILLO_HOSTS["sandbox"]


def answer(body: Any, status: int = 200, headers: dict[str, str] | None = None) -> httpx.Response:
  return httpx.Response(status, content=json.dumps(body), headers={"content-type": "application/json", **(headers or {})})


def jwt(claims: dict[str, Any]) -> str:
  """A JWT-shaped partner token carrying the claims (the signature is not read)."""

  def part(value: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

  return f"{part({'alg': 'RS256'})}.{part(claims)}.sig"


class BilloFake:
  """Issues both kinds of token and hands every other request to `responder`."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.requests: list[httpx.Request] = []
    self.partner_token = jwt({"partner_customer_id": "pc-fortknox", "scope": ["mailbox.all", "partner.all"]})
    # Answers of the partner token endpoint that come before a token is issued.
    self.token_answers: list[httpx.Response] = []
    self.responder: Callable[[str], httpx.Response] = lambda url: answer({})
    monkeypatch.setattr(fetch_module, "_client", httpx.AsyncClient(transport=httpx.MockTransport(self._answer), timeout=None))

  def _answer(self, request: httpx.Request) -> httpx.Response:
    self.requests.append(request)
    url = str(request.url)
    if url.endswith("/v1/auth/token"):
      if self.token_answers:
        return self.token_answers.pop(0)
      return answer({"accessToken": self.partner_token, "expiresIn": 900, "refreshToken": "r"})
    if url == HOSTS["identity"]:
      return answer({"access_token": "oauth", "expires_in": 28800})
    return self.responder(url)

  @property
  def token_calls(self) -> list[httpx.Request]:
    return [r for r in self.requests if str(r.url).endswith("/v1/auth/token")]

  @property
  def api_calls(self) -> list[httpx.Request]:
    return [r for r in self.requests if not str(r.url).endswith("/v1/auth/token") and str(r.url) != HOSTS["identity"]]


def body_of(request: httpx.Request) -> Any:
  return json.loads(request.content)
