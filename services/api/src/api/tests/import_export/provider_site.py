"""A provider's API behind the real clients: a handler answers each request by its URL, without the clients' throttle."""

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from api.common import fetch as fetch_module
from api.migration_providers.rate_limiter import TokenBucketRateLimiter

type Answer = Any
"""A JSON body, `(status, text)` for a refusal, or a ready response."""


class ProviderSite:
  def __init__(self) -> None:
    self.requests: list[httpx.URL] = []
    self.handler: Callable[[httpx.URL], Answer] = lambda url: (404, "")

  def __call__(self, request: httpx.Request) -> httpx.Response:
    self.requests.append(request.url)
    answer = self.handler(request.url)
    if isinstance(answer, httpx.Response):
      return answer
    if isinstance(answer, tuple):
      status, text = answer
      return httpx.Response(status, text=text if isinstance(text, str) else json.dumps(text))
    return httpx.Response(200, json=answer)

  @property
  def paths(self) -> list[str]:
    return [url.path for url in self.requests]


def provider_site(monkeypatch: pytest.MonkeyPatch) -> ProviderSite:
  async def no_throttle(_self: TokenBucketRateLimiter, _key: str) -> None:
    return None

  site = ProviderSite()
  monkeypatch.setattr(TokenBucketRateLimiter, "acquire", no_throttle)
  monkeypatch.setattr(fetch_module, "_client", httpx.AsyncClient(transport=httpx.MockTransport(site), timeout=None))
  return site
