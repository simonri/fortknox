"""Port of src/lib/http/__tests__/fetch-with-timeout.test.ts. The TS replaced globalThis.fetch; these replace
api.common.fetch.fetch, the module attribute fetch_with_timeout looks up at call time."""

import asyncio
import time
from typing import Any

import httpx
import pytest
from api.common import fetch as fetch_module
from api.common.abort import AbortController, DOMException
from api.common.fetch_with_timeout import FetchTimeoutError, FetchWithTimeoutOptions, fetch_with_timeout, is_timeout_error


def hanging_fetch(error_for):
  """A fetch that never answers and rejects when its signal aborts, with the error `error_for(reason)` builds."""
  calls: list[tuple[str, dict[str, Any]]] = []

  async def fetch(url: str, init: dict[str, Any]) -> httpx.Response:
    calls.append((url, init))
    rejected: asyncio.Future[httpx.Response] = asyncio.get_running_loop().create_future()
    signal = init.get("signal")
    if signal is not None:
      signal.add_event_listener(lambda: rejected.done() or rejected.set_exception(error_for(signal.reason)))
    return await rejected

  fetch.calls = calls  # type: ignore[attr-defined]
  return fetch


def named_error(message: str, name: str) -> Exception:
  error = Exception(message)
  error.name = name  # type: ignore[attr-defined]
  return error


class TestFetchWithTimeout:
  @pytest.mark.asyncio
  async def test_returns_the_response_when_fetch_resolves_before_the_deadline(self, monkeypatch: pytest.MonkeyPatch) -> None:
    response = httpx.Response(200, content=b"ok")
    calls: list[str] = []

    async def fetch(url: str, init: dict[str, Any]) -> httpx.Response:
      calls.append(url)
      return response

    monkeypatch.setattr(fetch_module, "fetch", fetch)
    result = await fetch_with_timeout("https://example.test/", {"method": "POST"}, FetchWithTimeoutOptions(timeout_ms=1000, description="test fetch"))
    assert result is response
    assert calls == ["https://example.test/"]

  @pytest.mark.asyncio
  async def test_throws_timeout_error_when_fetch_hangs_past_the_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
    def error_for(reason: Any) -> Exception:
      return named_error("aborted", reason.name if isinstance(reason, DOMException) else "AbortError")

    monkeypatch.setattr(fetch_module, "fetch", hanging_fetch(error_for))
    start = time.monotonic()
    with pytest.raises(FetchTimeoutError):
      await fetch_with_timeout("https://example.test/", {"method": "POST"}, FetchWithTimeoutOptions(timeout_ms=50, description="slow fetch"))
    elapsed_ms = (time.monotonic() - start) * 1000
    assert elapsed_ms >= 40
    assert elapsed_ms < 1000

  @pytest.mark.asyncio
  async def test_includes_the_description_and_timeout_ms_in_the_error_message(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch_module, "fetch", hanging_fetch(lambda reason: named_error("aborted", "TimeoutError")))
    with pytest.raises(FetchTimeoutError) as info:
      await fetch_with_timeout("https://example.test/", {"method": "POST"}, FetchWithTimeoutOptions(timeout_ms=50, description="Fortnox token exchange"))
    assert info.value.name == "TimeoutError"
    assert "Fortnox token exchange" in str(info.value)
    assert "50" in str(info.value)
    assert is_timeout_error(info.value)

  @pytest.mark.asyncio
  async def test_propagates_non_timeout_errors_unchanged(self, monkeypatch: pytest.MonkeyPatch) -> None:
    network_error = TypeError("fetch failed")

    async def fetch(url: str, init: dict[str, Any]) -> httpx.Response:
      raise network_error

    monkeypatch.setattr(fetch_module, "fetch", fetch)
    with pytest.raises(TypeError) as info:
      await fetch_with_timeout("https://example.test/", {"method": "POST"}, FetchWithTimeoutOptions(timeout_ms=1000, description="test fetch"))
    assert info.value is network_error

  @pytest.mark.asyncio
  async def test_honours_an_external_abort_signal_without_labelling_it_a_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
    external = AbortController()
    monkeypatch.setattr(fetch_module, "fetch", hanging_fetch(lambda reason: named_error("aborted by caller", "AbortError")))
    task = asyncio.ensure_future(
      fetch_with_timeout(
        "https://example.test/",
        {"method": "POST", "signal": external.signal},
        FetchWithTimeoutOptions(timeout_ms=10_000, description="caller-cancelable fetch"),
      )
    )
    await asyncio.sleep(0)
    external.abort()
    with pytest.raises(Exception) as info:
      await task
    assert not isinstance(info.value, FetchTimeoutError)
    assert info.value.name == "AbortError"  # type: ignore[attr-defined]


class TestTheRealFetchHonoursTheSignal:
  @pytest.mark.asyncio
  async def test_a_hanging_transport_times_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
    """The fakes above stand in for fetch; this drives api.common.fetch itself, whose request races the signal."""

    async def handler(request: httpx.Request) -> httpx.Response:
      await asyncio.sleep(3600)
      raise AssertionError("unreachable")

    monkeypatch.setattr(fetch_module, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=None))
    with pytest.raises(FetchTimeoutError, match="token exchange timed out after 50ms"):
      await fetch_with_timeout("https://example.test/", {"method": "POST"}, FetchWithTimeoutOptions(timeout_ms=50, description="token exchange"))


class TestTheRealFetchKeepsNoCookies:
  @pytest.mark.asyncio
  async def test_a_set_cookie_is_not_sent_on_a_redirect_hop_or_the_next_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
    """Node's fetch has no cookie jar: one site's cookies never follow the shared client."""
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
      seen.append((request.url.path, request.headers.get("cookie")))
      location = {"location": "/hop"} if request.url.path == "/first" else {}
      return httpx.Response(302 if location else 200, headers={"set-cookie": "a=1; Path=/", **location})

    monkeypatch.setattr(fetch_module, "_client", None)
    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", lambda _client, _url: httpx.MockTransport(handler))
    await fetch_module.fetch("https://example.test/first")
    await fetch_module.fetch("https://example.test/second")
    assert seen == [("/first", None), ("/hop", None), ("/second", None)]
