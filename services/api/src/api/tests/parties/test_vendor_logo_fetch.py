"""Port of src/lib/vendor-logos/__tests__/fetch.test.ts: a fake web in place of the network, URL -> reply."""

import asyncio
import base64
import io
import time
from collections.abc import Mapping
from typing import Any, Literal

import httpx
import pytest
from api.common.abort import race_signal
from api.common.whatwg_url import url_hostname
from api.parties.vendor_logos.fetch import MAX_HTML_BYTES, USER_AGENT, FetchDeps, FetchOutcome, decode_data_url, fetch_vendor_icon, icon_candidates, read_capped
from api.parties.vendor_logos.html import IconLink
from api.webhooks.service import WebhookUrlValidationError, WebhookUrlValidationOk, WebhookUrlValidationResult
from PIL import Image

pytestmark = pytest.mark.asyncio

type Reply = httpx.Response | Literal["timeout", "network"]


def square(size: int) -> bytes:
  out = io.BytesIO()
  Image.new("RGBA", (size, size), "#1e40af").save(out, format="PNG")
  return out.getvalue()


TILE, SMALL = square(180), square(32)
SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/></svg>'


def html(head: str) -> httpx.Response:
  body = f"<!doctype html><html><head>{head}</head><body></body></html>"
  return httpx.Response(200, content=body, headers={"content-type": "text/html; charset=utf-8"})


def image(data: bytes, mime: str = "image/png", **headers: str) -> httpx.Response:
  return httpx.Response(200, content=data, headers={"content-type": mime, **{k.replace("_", "-"): v for k, v in headers.items()}})


def redirect(location: str, status: int = 302) -> httpx.Response:
  return httpx.Response(status, headers={"location": location})


class Web:
  """Unknown URLs are 404. Records every request."""

  def __init__(self, routes: Mapping[str, Reply], *, unsafe_hosts: tuple[str, ...] = (), no_dns: tuple[str, ...] = ()) -> None:
    self.routes, self.unsafe_hosts, self.no_dns = routes, unsafe_hosts, no_dns
    self.calls: list[tuple[str, Any]] = []
    self.deps = FetchDeps(fetch_impl=self.fetch, validate_url=self.validate)

  @property
  def urls(self) -> list[str]:
    return [url for url, _ in self.calls]

  async def fetch(self, url: str, init: Any) -> httpx.Response:
    self.calls.append((url, init))
    reply = self.routes.get(url, httpx.Response(404, text="not found"))
    if reply == "timeout":
      raise TimeoutError("timed out")
    if reply == "network":
      raise httpx.ConnectError("fetch failed")
    assert isinstance(reply, httpx.Response)
    return reply

  async def validate(self, url: str) -> WebhookUrlValidationResult:
    host = url_hostname(url) or ""
    if host in self.no_dns:
      return WebhookUrlValidationError("no_dns_records", "")
    if host in self.unsafe_hosts:
      return WebhookUrlValidationError("private_address", "")
    return WebhookUrlValidationOk(hostname=host, resolved_addresses=["93.184.216.34"])


def found(outcome: FetchOutcome) -> str | None:
  assert outcome.status == "found", outcome
  assert outcome.icon
  assert outcome.icon.png.startswith(b"\x89PNG")
  return outcome.source


class TestFetchVendorIcon:
  async def test_takes_the_largest_apple_touch_icon_names_itself_and_never_follows_redirects_blindly(self) -> None:
    web = Web(
      {
        "https://loopia.se/": html(
          '<link rel="apple-touch-icon" sizes="120x120" href="/t120.png"><link rel="apple-touch-icon" sizes="180x180" href="/t180.png">'
        ),
        "https://loopia.se/t180.png": image(TILE),
      }
    )
    assert found(await fetch_vendor_icon("loopia.se", web.deps)) == "apple-touch-icon"
    assert web.urls == ["https://loopia.se/robots.txt", "https://loopia.se/", "https://loopia.se/t180.png"]
    assert {init["redirect"] for _, init in web.calls} == {"manual"}
    assert {init["headers"]["user-agent"] for _, init in web.calls} == {USER_AGENT}
    assert USER_AGENT.startswith("FortknoxLogoFetcher/1.0 (+http")

  async def test_falls_through_the_order_svg_icon_then_a_large_icon_then_the_root_apple_touch_icon(self) -> None:
    a = Web(
      {
        "https://a.se/": html('<link rel="apple-touch-icon" href="/gone.png"><link rel="icon" type="image/svg+xml" href="/i.svg">'),
        "https://a.se/i.svg": image(SVG.encode(), "image/svg+xml"),
      }
    )
    assert found(await fetch_vendor_icon("a.se", a.deps)) == "svg-icon"

    b = Web(
      {
        "https://b.se/": html('<link rel="icon" sizes="32x32" href="/i32.png"><link rel="icon" sizes="192x192" href="/i192.png">'),
        "https://b.se/i192.png": image(TILE),
      }
    )
    assert found(await fetch_vendor_icon("b.se", b.deps)) == "icon"
    assert not any(url.endswith("/i32.png") for url in b.urls)

    c = Web({"https://c.se/": html(""), "https://c.se/apple-touch-icon.png": image(TILE)})
    assert found(await fetch_vendor_icon("c.se", c.deps)) == "root-apple-touch-icon"

  async def test_is_missing_when_the_only_icons_are_too_small_or_not_images(self) -> None:
    web = Web(
      {
        "https://d.se/": html('<link rel="apple-touch-icon" href="/t.png"><link rel="icon" href="/x.png">'),
        "https://d.se/t.png": image(SMALL),
        "https://d.se/x.png": image(b"<html>soft 404</html>", "text/html"),
      }
    )
    assert await fetch_vendor_icon("d.se", web.deps) == FetchOutcome("missing", "no_usable_icon")

  async def test_refuses_an_icon_over_300_kb_without_reading_it(self) -> None:
    web = Web(
      {
        "https://e.se/": html('<link rel="apple-touch-icon" href="/big.png">'),
        "https://e.se/big.png": image(TILE, content_length=str(400 * 1024)),
      }
    )
    assert (await fetch_vendor_icon("e.se", web.deps)).status == "missing"

  async def test_follows_at_most_three_redirects_checking_every_hop(self) -> None:
    ok = Web(
      {
        "https://f.se/": redirect("https://www.f.se/", 301),
        "https://www.f.se/": html('<link rel="apple-touch-icon" href="/t.png">'),
        "https://www.f.se/t.png": image(TILE),
      }
    )
    assert (await fetch_vendor_icon("f.se", ok.deps)).status == "found"

    loop = Web(
      {
        "https://g.se/": redirect("https://g.se/1"),
        "https://g.se/1": redirect("https://g.se/2"),
        "https://g.se/2": redirect("https://g.se/3"),
        "https://g.se/3": redirect("https://g.se/4"),
        "https://g.se/apple-touch-icon.png": image(TILE),
      }
    )
    assert found(await fetch_vendor_icon("g.se", loop.deps)) == "root-apple-touch-icon"
    assert "https://g.se/3" in loop.urls
    assert "https://g.se/4" not in loop.urls

  async def test_blocks_a_redirect_to_a_private_address_and_never_connects_to_it(self) -> None:
    web = Web({"https://h.se/": redirect("https://internal.h.se/")}, unsafe_hosts=("internal.h.se",))
    assert await fetch_vendor_icon("h.se", web.deps) == FetchOutcome("blocked", "unsafe_address")
    assert not any(url.startswith("https://internal.h.se") for url in web.urls)

  @pytest.mark.parametrize("target", ["https://169.254.169.254/", "https://2130706433/", "https://[::1]/", "https://localhost/", "https://u:p@h.se/"])
  async def test_never_requests_an_ip_literal_a_single_label_or_a_url_with_credentials(self, target: str) -> None:
    web = Web({"https://h.se/": redirect(target)})
    assert await fetch_vendor_icon("h.se", web.deps) == FetchOutcome("blocked", "unsafe_address")
    assert web.urls == ["https://h.se/robots.txt", "https://h.se/"]

  async def test_never_leaves_https_or_port_443(self) -> None:
    http = Web({"https://i.se/": redirect("http://i.se/", 301)})
    assert (await fetch_vendor_icon("i.se", http.deps)).status == "missing"
    assert not any(url.startswith("http://") for url in http.urls)

    port = Web({"https://j.se/": html('<link rel="apple-touch-icon" href="https://j.se:8443/t.png">'), "https://j.se:8443/t.png": image(TILE)})
    assert (await fetch_vendor_icon("j.se", port.deps)).status == "missing"
    assert not any(":8443" in url for url in port.urls)

  async def test_honours_robots_txt_for_our_product_token_or_the_star(self) -> None:
    everyone = Web({"https://k.se/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /\n")})
    assert await fetch_vendor_icon("k.se", everyone.deps) == FetchOutcome("blocked", "robots")
    assert everyone.urls == ["https://k.se/robots.txt"]

    ours = Web(
      {
        "https://l.se/robots.txt": httpx.Response(200, text="User-agent: FortknoxLogoFetcher\nDisallow: /icons/\n"),
        "https://l.se/": html('<link rel="apple-touch-icon" href="/icons/t.png">'),
        "https://l.se/apple-touch-icon.png": image(TILE),
      }
    )
    assert found(await fetch_vendor_icon("l.se", ours.deps)) == "root-apple-touch-icon"
    assert not any(url.endswith("/icons/t.png") for url in ours.urls)

  async def test_retries_later_when_robots_txt_or_the_site_is_unreachable(self) -> None:
    robots_5xx = Web({"https://m.se/robots.txt": httpx.Response(503)})
    assert await fetch_vendor_icon("m.se", robots_5xx.deps) == FetchOutcome("retry", "robots_unreachable")
    timeout = Web({"https://n.se/": "timeout"})
    assert await fetch_vendor_icon("n.se", timeout.deps) == FetchOutcome("retry", "timeout")
    network = Web({"https://n.se/": "network"})
    assert await fetch_vendor_icon("n.se", network.deps) == FetchOutcome("retry", "network")

  async def test_gives_up_on_a_dns_lookup_that_never_answers_and_never_connects(self) -> None:
    web = Web({"https://h.se/": html("")})

    async def hanging(_url: str) -> WebhookUrlValidationResult:
      await asyncio.Event().wait()
      raise AssertionError

    outcome = await fetch_vendor_icon("h.se", FetchDeps(fetch_impl=web.fetch, validate_url=hanging, timeout_ms=20))
    assert outcome.status == "retry"
    assert web.calls == []

  async def test_never_waits_past_the_domain_budget_whatever_the_per_request_timeout(self) -> None:
    clock = 0.0

    async def slow(_url: str, init: Any) -> httpx.Response:
      # A host that answers after 5 s, unless the request is aborted first.
      await race_signal(asyncio.sleep(5), init["signal"])
      return httpx.Response(200)

    async def late(url: str) -> WebhookUrlValidationResult:
      # The session started at 0; its first request goes out with 10 ms of the 45 s budget left.
      nonlocal clock
      clock = 45_000 - 10
      return WebhookUrlValidationOk(hostname=url, resolved_addresses=[])

    started = time.monotonic()
    outcome = await fetch_vendor_icon("b2.se", FetchDeps(fetch_impl=slow, validate_url=late, now=lambda: clock, timeout_ms=8_000))
    assert outcome.status == "retry"
    assert time.monotonic() - started < 2

  async def test_is_blocked_on_a_403_missing_without_dns_excluded_without_a_request(self) -> None:
    forbidden = Web({"https://o.se/": httpx.Response(403)})
    assert await fetch_vendor_icon("o.se", forbidden.deps) == FetchOutcome("blocked", "http_403")
    gone = Web({}, no_dns=("p.se",))
    assert await fetch_vendor_icon("p.se", gone.deps) == FetchOutcome("missing", "no_dns")
    excluded = Web({})
    assert await fetch_vendor_icon("skatteverket.se", excluded.deps) == FetchOutcome("excluded")
    assert await fetch_vendor_icon("billogram.com", excluded.deps) == FetchOutcome("excluded")
    assert excluded.calls == []

  async def test_reads_an_inline_data_icon_without_a_request(self) -> None:
    data_url = f"data:image/png;base64,{base64.b64encode(TILE).decode()}"
    web = Web({"https://q.se/": html(f'<link rel="apple-touch-icon" href="{data_url}">')})
    assert found(await fetch_vendor_icon("q.se", web.deps)) == "apple-touch-icon"
    assert web.urls == ["https://q.se/robots.txt", "https://q.se/"]

  async def test_skips_a_data_icon_whose_scheme_is_not_lower_case(self) -> None:
    data_url = f"DATA:image/png;base64,{base64.b64encode(TILE).decode()}"
    web = Web({"https://q.se/": html(f'<link rel="apple-touch-icon" href="{data_url}">')})
    assert await fetch_vendor_icon("q.se", web.deps) == FetchOutcome("missing", "no_usable_icon")

  async def test_refuses_a_redirect_to_another_scheme(self) -> None:
    web = Web({"https://q.se/": httpx.Response(302, headers={"location": "mailto:info@q.se"})})
    assert (await fetch_vendor_icon("q.se", web.deps)).status != "found"
    assert web.urls[:2] == ["https://q.se/robots.txt", "https://q.se/"]


class TestHelpers:
  async def test_truncates_a_page_at_the_cap_and_refuses_an_icon_over_it(self) -> None:
    async def chunks() -> Any:
      for _ in range(MAX_HTML_BYTES // 1000 + 2):
        yield b"a" * 1000

    page = await read_capped(httpx.Response(200, content=chunks()), MAX_HTML_BYTES, "truncate")
    assert page is not None
    assert len(page) == MAX_HTML_BYTES
    assert await read_capped(httpx.Response(200, content=chunks()), 1500, "refuse") is None

  async def test_decodes_only_image_data_urls(self) -> None:
    assert decode_data_url("data:image/svg+xml,%3Csvg%3E%3C%2Fsvg%3E") == b"<svg></svg>"
    assert decode_data_url("data:text/html;base64,PGh0bWw+") is None

  async def test_orders_candidates_and_adds_the_root_icon_once(self) -> None:
    links = [IconLink("icon", "https://x.se/32.png", 32), IconLink("apple-touch-icon", "https://x.se/apple-touch-icon.png", None)]
    assert icon_candidates(links, "https://x.se/") == [("https://x.se/apple-touch-icon.png", "apple-touch-icon")]
