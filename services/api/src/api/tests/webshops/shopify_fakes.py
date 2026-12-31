"""Shopify's HTTP side for the client tests: the queued answers of `fetch`, and the SSRF guard's DNS check, which passes
unless a case sets a verdict. The backoff waits are recorded, not slept."""

import json
from typing import Any

import httpx
import pytest
from api.common import fetch as fetch_module
from api.common import utils
from api.common.whatwg_url import url_hostname
from api.webhooks import service as webhooks_service
from api.webhooks.service import WebhookUrlValidationOk, WebhookUrlValidationResult


def json_response(body: Any, status: int = 200) -> httpx.Response:
  return httpx.Response(status, json=body)


class ShopifyHttp:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.answers: list[httpx.Response | Exception] = []
    self.always: httpx.Response | None = None
    self.calls: list[tuple[str, Any]] = []
    self.validated: list[str] = []
    self.verdict: WebhookUrlValidationResult | None = None
    self.waits: list[float] = []

    async def fetch(url: str, init: Any = None) -> httpx.Response:
      self.calls.append((url, init))
      if self.answers:
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
          raise answer
        return answer
      assert self.always is not None, f"unexpected request to {url}"
      return self.always

    async def validate(raw_url: str, _resolvers: Any = None) -> WebhookUrlValidationResult:
      self.validated.append(raw_url)
      return self.verdict or WebhookUrlValidationOk(hostname=url_hostname(raw_url) or "", resolved_addresses=["203.0.113.10"])

    async def sleep(ms: float) -> None:
      self.waits.append(ms)

    monkeypatch.setattr(fetch_module, "fetch", fetch)
    monkeypatch.setattr(webhooks_service, "validate_webhook_url", validate)
    monkeypatch.setattr(utils, "sleep", sleep)

  def queue(self, *answers: httpx.Response | Exception) -> None:
    self.answers.extend(answers)

  def body(self, call: int = 0) -> Any:
    return json.loads(self.calls[call][1]["body"])

  def query(self, call: int = 0) -> str:
    return self.body(call)["query"]
