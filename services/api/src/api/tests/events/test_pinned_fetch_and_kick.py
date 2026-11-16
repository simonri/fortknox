"""Ports of src/lib/webhooks/__tests__/pinned-fetch.test.ts and dispatch-kick.test.ts.

The TS stubbed node:https.request; here an httpx.MockTransport records the request the pinned transport sends (URL host,
Host header, the `sni_hostname` extension, body).
"""

import asyncio
from typing import Any

import httpx
import pytest
from api.webhooks import dispatch_kick
from api.webhooks.dispatch_kick import KICK_ACTOR, KICK_BATCH_SIZE, kick_webhook_dispatch
from api.webhooks.pinned_fetch import PinnedFetchDeps, PinnedFetchInit, pinned_https_fetch
from api.webhooks.service import WebhookUrlValidationError, WebhookUrlValidationOk


def validator(addresses: list[str]) -> Any:
  async def validate(url: str) -> WebhookUrlValidationOk:
    return WebhookUrlValidationOk(hostname="example.com", resolved_addresses=addresses)

  return validate


def init(body: str = "", max_bytes: int = 1024, headers: dict[str, str] | None = None, timeout_ms: int = 1000) -> PinnedFetchInit:
  return PinnedFetchInit(method="POST", headers=headers or {}, body=body, timeout_ms=timeout_ms, max_response_bytes=max_bytes)


class Recorder:
  def __init__(self, handler: Any) -> None:
    self.requests: list[httpx.Request] = []
    self.handler = handler

  def transport(self) -> httpx.MockTransport:
    async def handle(request: httpx.Request) -> httpx.Response:
      self.requests.append(request)
      await request.aread()
      return await self.handler(request) if asyncio.iscoroutinefunction(self.handler) else self.handler(request)

    return httpx.MockTransport(handle)


class TestPinnedHttpsFetch:
  @pytest.mark.asyncio
  async def test_pins_the_socket_to_the_validated_ip_keeping_sni_and_host_on_the_hostname(self) -> None:
    rec = Recorder(lambda r: httpx.Response(200, content=b"ok"))
    result = await pinned_https_fetch(
      "https://example.com/hooks",
      init(body='{"hello":"world"}', headers={"X-Gnubok-Event": "invoice.paid"}),
      PinnedFetchDeps(validate_url=validator(["203.0.113.42"]), transport=rec.transport()),
    )
    assert result.kind == "ok"
    assert (result.status, result.body, result.pinned_address) == (200, "ok", "203.0.113.42")  # type: ignore[union-attr]
    [request] = rec.requests
    # The socket goes to the IP: no re-resolution.
    assert request.url.host == "203.0.113.42" and request.url.path == "/hooks"
    # SNI carries the hostname so the receiver's certificate validates.
    assert request.extensions["sni_hostname"] == "example.com"
    # Host carries the hostname for vhost routing; the dispatcher's header survives.
    assert request.headers["host"] == "example.com"
    assert request.headers["X-Gnubok-Event"] == "invoice.paid"
    assert request.content == b'{"hello":"world"}'

  @pytest.mark.asyncio
  async def test_includes_the_port_in_the_host_header_when_non_default(self) -> None:
    rec = Recorder(lambda r: httpx.Response(204))
    await pinned_https_fetch("https://example.com:8443/hooks", init(), PinnedFetchDeps(validate_url=validator(["203.0.113.42"]), transport=rec.transport()))
    [request] = rec.requests
    assert request.url.port == 8443
    assert request.headers["host"] == "example.com:8443"

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
    ("url", "target"),
    [
      # new URL turns '\\' into '/' in a special URL's path (Node: '/a/b?x=1').
      ("https://h.example/a\\b?x=1", "/a/b?x=1"),
      ("https://h.example", "/"),
      ("https://h.example/a/%2e%2E/b/./c?#frag", "/b/c"),
      ("https://h.example/ä b\"<>^`{}|?q=ä '\"<>`{}|^", "/%C3%A4%20b%22%3C%3E%5E%60%7B%7D|?q=%C3%A4%20%27%22%3C%3E`{}|^"),
      ("https://h.example/[x]%zz?[y]%", "/[x]%zz?[y]%"),
    ],
  )
  async def test_sends_new_urls_pathname_and_search_as_the_request_target(self, url: str, target: str) -> None:
    rec = Recorder(lambda r: httpx.Response(204))
    result = await pinned_https_fetch(url, init(), PinnedFetchDeps(validate_url=validator(["203.0.113.42"]), transport=rec.transport()))
    assert result.kind == "ok"
    [request] = rec.requests
    assert request.url.raw_path.decode("ascii") == target

  @pytest.mark.asyncio
  async def test_refuses_a_url_whose_path_does_not_parse_without_opening_a_socket(self) -> None:
    rec = Recorder(lambda r: httpx.Response(200))
    # A guard double that lets a non-special URL through: the path has no WHATWG reading the transport may use.
    result = await pinned_https_fetch("foo://h.example/a", init(), PinnedFetchDeps(validate_url=validator(["203.0.113.42"]), transport=rec.transport()))
    assert result.kind == "unsafe_url"
    assert (result.reason, result.detail) == ("invalid_url", "URL did not parse.")  # type: ignore[union-attr]
    assert rec.requests == []

  @pytest.mark.asyncio
  async def test_returns_unsafe_url_when_validation_rejects_the_hostname(self) -> None:
    rec = Recorder(lambda r: httpx.Response(200))

    async def refuse(url: str) -> WebhookUrlValidationError:
      return WebhookUrlValidationError("private_address", "10.0.0.1 is private")

    result = await pinned_https_fetch("https://internal.example/hooks", init(), PinnedFetchDeps(validate_url=refuse, transport=rec.transport()))
    assert result.kind == "unsafe_url"
    assert (result.reason, result.pinned_address) == ("private_address", None)  # type: ignore[union-attr]
    # Critically: no socket was opened.
    assert rec.requests == []

  @pytest.mark.asyncio
  async def test_treats_3xx_responses_as_redirect_blocked(self) -> None:
    rec = Recorder(lambda r: httpx.Response(302, headers={"location": "https://elsewhere.example/"}))
    result = await pinned_https_fetch("https://example.com/hooks", init(), PinnedFetchDeps(validate_url=validator(["203.0.113.42"]), transport=rec.transport()))
    assert result.kind == "redirect_blocked"
    assert (result.status, result.pinned_address) == (302, "203.0.113.42")  # type: ignore[union-attr]
    assert len(rec.requests) == 1

  @pytest.mark.asyncio
  async def test_maps_transport_errors_to_transport_error(self) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
      raise httpx.ConnectError("ECONNREFUSED 203.0.113.42:443", request=request)

    rec = Recorder(refuse)
    result = await pinned_https_fetch("https://example.com/hooks", init(), PinnedFetchDeps(validate_url=validator(["203.0.113.42"]), transport=rec.transport()))
    assert result.kind == "transport_error"
    assert "ECONNREFUSED" in result.detail and result.pinned_address == "203.0.113.42"  # type: ignore[union-attr]

  @pytest.mark.asyncio
  async def test_maps_timeout_events_to_timeout(self) -> None:
    def idle(request: httpx.Request) -> httpx.Response:
      raise httpx.ReadTimeout("timed out", request=request)

    rec = Recorder(idle)
    result = await pinned_https_fetch("https://example.com/hooks", init(), PinnedFetchDeps(validate_url=validator(["203.0.113.42"]), transport=rec.transport()))
    assert result.kind == "timeout"
    assert result.detail == "Socket idle for 1000 ms"  # type: ignore[union-attr]

    async def slow(request: httpx.Request) -> httpx.Response:
      await asyncio.sleep(1)
      return httpx.Response(200)

    rec = Recorder(slow)
    result = await pinned_https_fetch(
      "https://example.com/hooks", init(timeout_ms=20), PinnedFetchDeps(validate_url=validator(["203.0.113.42"]), transport=rec.transport())
    )
    assert result.kind == "timeout"
    assert result.detail == "Request exceeded 20 ms wall-clock"  # type: ignore[union-attr]

  @pytest.mark.asyncio
  async def test_truncates_the_response_body_at_max_response_bytes(self) -> None:
    rec = Recorder(lambda r: httpx.Response(200, headers={"content-type": "text/plain"}, content=b"x" * 10_000))
    result = await pinned_https_fetch(
      "https://example.com/hooks", init(max_bytes=100), PinnedFetchDeps(validate_url=validator(["203.0.113.42"]), transport=rec.transport())
    )
    assert result.kind == "ok"
    assert len(result.body) == 100 and result.body_truncated is True  # type: ignore[union-attr]

  @pytest.mark.asyncio
  async def test_picks_the_first_resolved_ip_deterministically(self) -> None:
    rec = Recorder(lambda r: httpx.Response(200))
    await pinned_https_fetch(
      "https://example.com/hooks", init(), PinnedFetchDeps(validate_url=validator(["203.0.113.42", "198.51.100.55"]), transport=rec.transport())
    )
    assert rec.requests[0].url.host == "203.0.113.42"

  @pytest.mark.asyncio
  async def test_brackets_an_ipv6_address_and_joins_repeated_headers(self) -> None:
    rec = Recorder(lambda r: httpx.Response(200, headers=[("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")]))
    result = await pinned_https_fetch("https://example.com/hooks", init(), PinnedFetchDeps(validate_url=validator(["2001:db8::1"]), transport=rec.transport()))
    assert rec.requests[0].url.host == "2001:db8::1"
    assert result.headers["set-cookie"] == "a=1, b=2"  # type: ignore[union-attr]

  @pytest.mark.asyncio
  async def test_folds_repeated_response_headers_as_node_incoming_message_does(self) -> None:
    # Node keeps the first value of its drop-duplicates headers, joins cookie with '; ' and the rest with ', '
    # (checked against a local node:http server: content-type 'application/json', x-request-id 'a, b').
    rec = Recorder(
      lambda r: httpx.Response(
        200,
        headers=[
          ("Content-Type", "application/json"),
          ("Content-Type", "text/html"),
          ("X-Request-Id", "a"),
          ("X-Request-Id", "b"),
          ("Content-Length", "0"),
          ("Content-Length", "0"),
          ("Retry-After", "5"),
          ("Retry-After", "60"),
          ("Cookie", "x=1"),
          ("Cookie", "y=2"),
        ],
      )
    )
    result = await pinned_https_fetch("https://example.com/hooks", init(), PinnedFetchDeps(validate_url=validator(["203.0.113.42"]), transport=rec.transport()))
    assert result.headers == {  # type: ignore[union-attr]
      "content-type": "application/json",
      "x-request-id": "a, b",
      "content-length": "0",
      "retry-after": "5",
      "cookie": "x=1; y=2",
    }


# ── dispatch kick ────────────────────────────────────────────────────────────────────────────────────────────────


async def flush() -> None:
  """Lets the scheduled task run."""
  await asyncio.sleep(0.01)


class Dispatch:
  def __init__(self, error: Exception | None = None, delay: float = 0) -> None:
    self.calls: list[dict[str, Any]] = []
    self.error = error
    self.delay = delay
    self.settled = False

  async def __call__(self, **kwargs: Any) -> None:
    self.calls.append(kwargs)
    if self.delay:
      await asyncio.sleep(self.delay)
    self.settled = True
    if self.error:
      raise self.error


class TestKickWebhookDispatch:
  @pytest.mark.asyncio
  async def test_runs_one_dispatch_cycle_with_the_small_kick_batch_size(self) -> None:
    dispatch = Dispatch()
    kick_webhook_dispatch(dispatch)
    await flush()
    assert dispatch.calls == [{"batch_size": KICK_BATCH_SIZE}]

  def test_claims_far_fewer_rows_than_the_cron(self) -> None:
    assert KICK_BATCH_SIZE < 50

  @pytest.mark.asyncio
  async def test_returns_synchronously_the_emitter_never_waits_on_receiver_http(self) -> None:
    dispatch = Dispatch(delay=0.02)
    returned = kick_webhook_dispatch(dispatch)  # type: ignore[func-returns-value]
    assert returned is None
    assert dispatch.settled is False
    await asyncio.sleep(0.05)
    assert dispatch.settled is True

  @pytest.mark.asyncio
  async def test_coalesces_a_burst_of_kicks_into_a_single_cycle(self) -> None:
    dispatch = Dispatch()
    for _ in range(100):
      kick_webhook_dispatch(dispatch)
    await flush()
    assert len(dispatch.calls) == 1

  @pytest.mark.asyncio
  async def test_accepts_a_new_kick_once_the_previous_cycle_has_started(self) -> None:
    dispatch = Dispatch()
    kick_webhook_dispatch(dispatch)
    await flush()
    kick_webhook_dispatch(dispatch)
    await flush()
    assert len(dispatch.calls) == 2

  @pytest.mark.asyncio
  async def test_swallows_a_dispatch_failure(self) -> None:
    dispatch = Dispatch(error=RuntimeError("receiver unreachable"))
    kick_webhook_dispatch(dispatch)
    await flush()
    assert len(dispatch.calls) == 1

  @pytest.mark.asyncio
  async def test_does_not_wedge_the_coalescing_flag_when_a_cycle_fails(self) -> None:
    kick_webhook_dispatch(Dispatch(error=RuntimeError("boom")))
    await flush()
    ok = Dispatch()
    kick_webhook_dispatch(ok)
    await flush()
    assert len(ok.calls) == 1

  @pytest.mark.asyncio
  async def test_inside_a_request_it_enqueues_one_kick_job_flushed_after_commit(self, job_queue_manager: Any) -> None:
    for _ in range(10):
      kick_webhook_dispatch()
    assert [job[0] for job in job_queue_manager._enqueued_jobs] == [KICK_ACTOR]
    # The next request (a fresh queue) may kick again.
    job_queue_manager.reset()
    kick_webhook_dispatch()
    assert [job[0] for job in job_queue_manager._enqueued_jobs] == [KICK_ACTOR]
    assert dispatch_kick._kick_pending is False
