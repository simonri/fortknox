"""Port of src/lib/http/__tests__/safe-fetch.test.ts. Every case injects the URL validator (the webhook module's
validate_webhook_url is a stub until events lands) and the transport, as the TS did."""

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from api.common.safe_fetch import SafeFetchDeps, SafeFetchOptions, UnsafeUrlError, is_unsafe_url_error, read_body_with_cap, safe_fetch
from api.common.whatwg_url import url_hostname
from api.webhooks.service import DnsResolvers, WebhookUrlValidationError, WebhookUrlValidationOk


class Recorder:
  """An async test double recording its calls (vi.fn): it answers `result`, raises `error`, or calls `answer`."""

  def __init__(self, result: Any = None, error: BaseException | None = None, answer: Any = None) -> None:
    self.calls: list[tuple[Any, ...]] = []
    self.result = result
    self.error = error
    self.answer = answer

  async def __call__(self, *args: Any) -> Any:
    self.calls.append(args)
    if self.error is not None:
      raise self.error
    if self.answer is not None:
      return self.answer(*args)
    return self.result


def ok_validator(addresses: list[str] | None = None) -> Recorder:
  return Recorder(answer=lambda raw_url, opts: WebhookUrlValidationOk(hostname=url_hostname(raw_url) or "", resolved_addresses=addresses or ["203.0.113.10"]))


def refusing_validator(reason: str, detail: str = "nope") -> Recorder:
  return Recorder(result=WebhookUrlValidationError(reason=reason, detail=detail))  # type: ignore[arg-type]


def redirect_response(status: int, location: str | None = None) -> httpx.Response:
  return httpx.Response(status, headers={"location": location} if location else {})


class TestSafeFetch:
  @pytest.mark.asyncio
  async def test_validates_the_hostname_forces_redirect_manual_and_returns_the_response(self) -> None:
    calls: list[tuple[str, DnsResolvers | None]] = []

    async def validate_url(raw_url: str, opts: DnsResolvers | None) -> WebhookUrlValidationOk:
      calls.append((raw_url, opts))
      return WebhookUrlValidationOk(hostname="shop.example.se", resolved_addresses=["203.0.113.10"])

    response = httpx.Response(200, content=b"ok")
    fetch_impl = Recorder(result=response)
    result = await safe_fetch(
      "https://shop.example.se/wp-json/",
      {"headers": {"Accept": "application/json"}},
      SafeFetchOptions(),
      SafeFetchDeps(validate_url=validate_url, fetch_impl=fetch_impl),
    )
    assert result is response
    assert calls == [("https://shop.example.se/wp-json/", None)]
    assert fetch_impl.calls == [("https://shop.example.se/wp-json/", {"headers": {"Accept": "application/json"}, "redirect": "manual"})]

  @pytest.mark.asyncio
  async def test_refuses_a_url_whose_hostname_resolves_to_a_private_address_without_opening_a_socket(self) -> None:
    fetch_impl = Recorder()
    with pytest.raises(UnsafeUrlError) as info:
      await safe_fetch(
        "https://internal.example/",
        {},
        SafeFetchOptions(),
        SafeFetchDeps(validate_url=refusing_validator("private_address", "10.0.0.4 is private"), fetch_impl=fetch_impl),
      )
    assert is_unsafe_url_error(info.value)
    assert info.value.reason == "private_address"
    assert info.value.detail == "10.0.0.4 is private"
    assert fetch_impl.calls == []

  @pytest.mark.asyncio
  async def test_classifies_ip_literal_hostnames_without_dns(self) -> None:
    fetch_impl = Recorder()

    async def validate_url(raw_url: str, opts: DnsResolvers | None) -> WebhookUrlValidationError:
      # Behave like the real validator: consume the injected resolvers.
      assert opts is not None and opts.resolve4 is not None and opts.resolve6 is not None
      host = url_hostname(raw_url) or ""
      try:
        v4 = await opts.resolve4(host)
      except Exception:
        v4 = []
      try:
        v6 = await opts.resolve6(host)
      except Exception:
        v6 = []
      return WebhookUrlValidationError(reason="metadata_address", detail=f"resolved {','.join([*v4, *v6])}")

    with pytest.raises(UnsafeUrlError) as info:
      await safe_fetch("https://169.254.169.254/latest/meta-data/", {}, SafeFetchOptions(), SafeFetchDeps(validate_url=validate_url, fetch_impl=fetch_impl))
    assert info.value.reason == "metadata_address"
    # The literal was handed to the classifier as the v4 answer and v6 had none.
    assert info.value.detail == "resolved 169.254.169.254"
    assert fetch_impl.calls == []

    # IPv6 literal: brackets are stripped before the family check.
    async def validate_v6(raw_url: str, opts: DnsResolvers | None) -> WebhookUrlValidationError:
      assert opts is not None and opts.resolve4 is not None and opts.resolve6 is not None
      v6 = await opts.resolve6("x")
      try:
        v4: Any = await opts.resolve4("x")
      except OSError as e:
        v4 = e.code  # type: ignore[attr-defined]
      return WebhookUrlValidationError(reason="loopback_address", detail=f"{v6[0]}|{v4}")

    with pytest.raises(UnsafeUrlError) as v6_info:
      await safe_fetch("https://[::1]/", {}, SafeFetchOptions(), SafeFetchDeps(validate_url=validate_v6, fetch_impl=fetch_impl))
    assert v6_info.value.detail == "::1|ENODATA"

  @pytest.mark.asyncio
  async def test_treats_any_3xx_as_a_refusal_instead_of_following_it(self) -> None:
    closed: list[bool] = []

    class Redirect:
      status_code = 302
      type = "basic"
      headers = httpx.Headers({"location": "http://169.254.169.254/"})

      async def aclose(self) -> None:
        closed.append(True)

    with pytest.raises(UnsafeUrlError) as info:
      await safe_fetch("https://shop.example.se/", {}, SafeFetchOptions(), SafeFetchDeps(validate_url=ok_validator(), fetch_impl=Recorder(result=Redirect())))
    assert is_unsafe_url_error(info.value)
    assert info.value.reason == "redirect_blocked"
    assert closed == [True]

  @pytest.mark.asyncio
  async def test_treats_an_opaque_redirect_response_as_a_refusal_too(self) -> None:
    class Opaque:
      status_code = 0
      type = "opaqueredirect"
      headers = httpx.Headers()

      async def aclose(self) -> None:
        pass

    with pytest.raises(UnsafeUrlError) as info:
      await safe_fetch("https://shop.example.se/", {}, SafeFetchOptions(), SafeFetchDeps(validate_url=ok_validator(), fetch_impl=Recorder(result=Opaque())))
    assert info.value.reason == "redirect_blocked"
    assert "with a redirect" in info.value.detail

  @pytest.mark.asyncio
  async def test_refuses_non_http_schemes_before_validation(self) -> None:
    validate_url = ok_validator()
    with pytest.raises(UnsafeUrlError) as info:
      await safe_fetch("file:///etc/passwd", {}, SafeFetchOptions(), SafeFetchDeps(validate_url=validate_url, fetch_impl=Recorder()))
    assert info.value.reason == "unsupported_scheme"
    assert validate_url.calls == []

    with pytest.raises(UnsafeUrlError) as invalid:
      await safe_fetch("not a url", {}, SafeFetchOptions(), SafeFetchDeps(validate_url=validate_url, fetch_impl=Recorder()))
    assert invalid.value.reason == "invalid_url"

  @pytest.mark.asyncio
  async def test_skips_the_address_check_for_a_trusted_origin_but_still_refuses_its_redirects(self) -> None:
    validate_url = refusing_validator("private_address")
    ok_response = httpx.Response(200, content=b"logo-bytes")
    fetch_impl = Recorder(result=ok_response)

    result = await safe_fetch(
      "http://192.168.1.50:8000/storage/v1/object/public/logos/a.png",
      {},
      SafeFetchOptions(trusted_origins=["http://192.168.1.50:8000/"]),
      SafeFetchDeps(validate_url=validate_url, fetch_impl=fetch_impl),
    )
    assert result is ok_response
    assert validate_url.calls == []

    # Different port is a different origin: back to the strict path.
    with pytest.raises(UnsafeUrlError) as other_port:
      await safe_fetch(
        "http://192.168.1.50:9000/x.png",
        {},
        SafeFetchOptions(trusted_origins=["http://192.168.1.50:8000"]),
        SafeFetchDeps(validate_url=validate_url, fetch_impl=fetch_impl),
      )
    assert other_port.value.reason == "private_address"

    # Trusted origin that answers with a redirect is still refused.
    with pytest.raises(UnsafeUrlError) as bounced:
      await safe_fetch(
        "http://192.168.1.50:8000/storage/v1/object/public/logos/b.png",
        {},
        SafeFetchOptions(trusted_origins=["http://192.168.1.50:8000"]),
        SafeFetchDeps(validate_url=validate_url, fetch_impl=Recorder(result=redirect_response(301))),
      )
    assert bounced.value.reason == "redirect_blocked"

  @pytest.mark.asyncio
  async def test_lets_transport_errors_propagate_unchanged_so_callers_keep_their_retry_semantics(self) -> None:
    boom = TypeError("fetch failed")
    with pytest.raises(TypeError) as info:
      await safe_fetch("https://shop.example.se/", {}, SafeFetchOptions(), SafeFetchDeps(validate_url=ok_validator(), fetch_impl=Recorder(error=boom)))
    assert info.value is boom


class _CountingStream(httpx.AsyncByteStream):
  def __init__(self, chunk: bytes, limit: int) -> None:
    self.chunk = chunk
    self.limit = limit
    self.pulls = 0

  async def __aiter__(self) -> AsyncIterator[bytes]:
    while self.pulls < self.limit:
      self.pulls += 1
      yield self.chunk


class TestReadBodyWithCap:
  @pytest.mark.asyncio
  async def test_returns_the_bytes_when_under_the_cap(self) -> None:
    body = await read_body_with_cap(httpx.Response(200, content=b"hello"), 1024)
    assert body == b"hello"

  @pytest.mark.asyncio
  async def test_rejects_on_a_declared_content_length_over_the_cap_without_reading_the_body(self) -> None:
    stream = _CountingStream(b"x" * 1024, 3 * 1024)
    response = httpx.Response(200, headers={"content-length": str(3 * 1024 * 1024)}, stream=stream)
    assert await read_body_with_cap(response, 2 * 1024 * 1024) is None
    assert stream.pulls == 0

  @pytest.mark.asyncio
  async def test_cuts_a_streamed_body_off_at_the_cap_when_the_length_header_is_absent_or_lies(self) -> None:
    stream = _CountingStream(b"\x00" * 1024, 100)
    response = httpx.Response(200, stream=stream)
    assert await read_body_with_cap(response, 3 * 1024) is None
    # Stopped shortly after crossing the cap, not after draining 100 KiB.
    assert stream.pulls < 10

  @pytest.mark.asyncio
  async def test_falls_back_to_a_whole_read_for_non_streaming_doubles_and_still_applies_the_cap(self) -> None:
    small = httpx.Response(200, content=bytes([1, 2, 3]))
    small.headers.pop("content-length")
    body = await read_body_with_cap(small, 10)
    assert body is not None and len(body) == 3

    big = httpx.Response(200, content=bytes(11))
    big.headers.pop("content-length")
    assert await read_body_with_cap(big, 10) is None


def mock_transport_fetch(connected: list[tuple[str, str, int | None]]) -> Any:
  """A fetch_impl over httpx with a MockTransport: it parses the URL exactly as the real transport does and records
  the scheme, host and port the request would have connected to."""

  def handler(request: httpx.Request) -> httpx.Response:
    connected.append((request.url.scheme, request.url.raw_host.decode(), request.url.port))
    return httpx.Response(200, content=b"ok")

  async def fetch_impl(url: str, init: Any) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
      return await client.get(url)

  return fetch_impl


class TestRegressionParserDifferential:
  """Fortknox regression: the check reads the URL with the WHATWG parser (as Node's fetch did), and httpx parses
  some authorities differently. Such a URL is refused before validation and before any connect."""

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
    ("raw_url", "trusted"),
    [
      ("https://trusted.internal\\@169.254.169.254/latest/meta-data", ["https://trusted.internal"]),
      ("https://example.com\\@169.254.169.254/", []),
      ("http://good.com\\.evil.com/", []),
      ("http://2130706433/", ["http://127.0.0.1"]),
      ("http://0x7f.1/", []),
      ("http://%31%32%37.0.0.1/", []),
      # Same host, different port: the trusted origin's port is 8000, httpx would connect to 6379.
      ("http://192.168.1.50:8000\\@192.168.1.50:6379/", ["http://192.168.1.50:8000"]),
    ],
  )
  async def test_refuses_a_url_whose_host_or_port_httpx_reads_differently(self, raw_url: str, trusted: list[str]) -> None:
    connected: list[tuple[str, str, int | None]] = []
    validate_url = ok_validator()
    with pytest.raises(UnsafeUrlError) as info:
      await safe_fetch(
        raw_url, {}, SafeFetchOptions(trusted_origins=trusted), SafeFetchDeps(validate_url=validate_url, fetch_impl=mock_transport_fetch(connected))
      )
    assert info.value.reason == "invalid_url"
    assert validate_url.calls == []
    assert connected == []

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
      ("https://user:pw@shop.example.se/", ("https", "shop.example.se", None)),
      ("https://blåbär.se/", ("https", "xn--blbr-noae.se", None)),
      ("https://EXAMPLE.com:443/", ("https", "example.com", None)),
      ("http://shop.example.se:8080/x?q=\\y", ("http", "shop.example.se", 8080)),
      ("https://[::1]/", ("https", "::1", None)),
    ],
  )
  async def test_still_fetches_urls_both_parsers_agree_on(self, raw_url: str, expected: tuple[str, str, int | None]) -> None:
    connected: list[tuple[str, str, int | None]] = []
    validate_url = ok_validator()
    response = await safe_fetch(raw_url, {}, SafeFetchOptions(), SafeFetchDeps(validate_url=validate_url, fetch_impl=mock_transport_fetch(connected)))
    assert response.status_code == 200
    assert len(validate_url.calls) == 1
    assert connected == [expected]
