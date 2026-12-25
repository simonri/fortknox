"""The global `fetch` the ported HTTP helpers call, over httpx (fetch_with_timeout, safe_fetch, execution_budget).

`await fetch(url, {method, headers, body, signal, redirect})` resolves with the response once the headers are in;
the body is streamed and read afterwards (`await res.aread()`, `res.aiter_bytes()`), as with a fetch Response. A
`signal` aborts the request and, while the caller is still reading, the body too (the request is cancelled and the
signal's reason raised). `redirect` is 'follow' (the default), 'manual' (a 3xx comes back as the response) or
'error' (a 3xx raises).

Callers look `fetch` up on this module at call time (`fetch_module.fetch(...)`), so a test replaces it the way the TS
tests replace `globalThis.fetch`. The transport is one shared client without a timeout of its own: timeouts are the
caller's, through the signal. Like Node's fetch it keeps no cookies: a Set-Cookie is never sent back.
"""

from collections.abc import AsyncIterator, Mapping, Sequence
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Literal, TypedDict

import httpx

from api.common.abort import AbortSignal, race_signal


class FetchInit(TypedDict, total=False):
  method: str
  headers: Mapping[str, str] | Sequence[tuple[str, str]]
  body: str | bytes | None
  signal: AbortSignal | None
  redirect: Literal["follow", "manual", "error"]


_client: httpx.AsyncClient | None = None


def _shared_client() -> httpx.AsyncClient:
  global _client
  if _client is None or _client.is_closed:
    _client = httpx.AsyncClient(timeout=None, cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])))
  return _client


class _SignalStream(httpx.AsyncByteStream):
  """A response body whose every read races the request's signal."""

  def __init__(self, inner: httpx.AsyncByteStream, signal: AbortSignal) -> None:
    self._inner = inner
    self._signal = signal

  async def __aiter__(self) -> AsyncIterator[bytes]:
    iterator = self._inner.__aiter__()
    while True:
      try:
        chunk = await race_signal(iterator.__anext__(), self._signal)
      except StopAsyncIteration:
        return
      yield chunk

  async def aclose(self) -> None:
    await self._inner.aclose()


async def fetch(url: str, init: FetchInit | None = None) -> httpx.Response:
  init = init or {}
  client = _shared_client()
  request = client.build_request(init.get("method") or "GET", url, headers=init.get("headers"), content=init.get("body"))
  redirect = init.get("redirect") or "follow"
  signal = init.get("signal")
  response = await race_signal(client.send(request, stream=True, follow_redirects=redirect == "follow"), signal)
  if redirect == "error" and response.is_redirect:
    await response.aclose()
    raise TypeError("fetch failed") from Exception("unexpected redirect")
  if signal is not None and isinstance(response.stream, httpx.AsyncByteStream):
    response.stream = _SignalStream(response.stream, signal)
  return response
