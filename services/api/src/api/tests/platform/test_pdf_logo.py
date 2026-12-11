"""api.common.pdf.logo.embeddable_logo_url (lib/pdf/logo.ts has no test of its own at the pin; its cases ran through
lib/invoices/__tests__/pdf-render-helpers.test.ts). As there, the transport (api.common.fetch's fetch) and the
outbound URL guard's DNS validator are faked and the real image pipeline runs. The deployment's own storage origin
(FORTKNOX_API_BASE_URL) is https://example.test."""

import base64
import io
from collections.abc import AsyncIterator
from typing import Any

import anyio
import httpx
import pytest
from api.common import fetch as fetch_module
from api.common.pdf import logo
from api.common.pdf.logo import embeddable_logo_url
from api.settings import settings
from api.webhooks import service as webhooks_service
from api.webhooks.service import WebhookUrlValidationError, WebhookUrlValidationOk
from PIL import Image

pytestmark = pytest.mark.asyncio

PNG_DATA_URL_PREFIX = "data:image/png;base64,"
SVG_LOGO = b'<svg xmlns="http://www.w3.org/2000/svg" width="120" height="40"><rect width="120" height="40" fill="#1a1a1a"/></svg>'


SVG_VIEWBOX_LOGO = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 60 30"><circle cx="30" cy="15" r="10" fill="red"/></svg>'


def raster(fmt: str, size: tuple[int, int] = (120, 40)) -> bytes:
  out = io.BytesIO()
  Image.new("RGB", size, "#1a1a1a").save(out, format=fmt)
  return out.getvalue()


def png_of(data_url: str | None) -> Image.Image:
  assert data_url is not None and data_url.startswith(PNG_DATA_URL_PREFIX)
  image = Image.open(io.BytesIO(base64.b64decode(data_url[len(PNG_DATA_URL_PREFIX) :])))
  assert image.format == "PNG"
  return image


class Fetch:
  def __init__(self, answer: Any) -> None:
    self.answer = answer
    self.calls: list[str] = []

  async def __call__(self, url: str, _init: Any) -> httpx.Response:
    self.calls.append(url)
    await anyio.sleep(0)
    return self.answer(url)


def guard(raw_url: str, _resolvers: Any) -> Any:
  """https hosts resolve to a public address except intranet.*; plain http is refused like the real guard does."""
  if not raw_url.startswith("https:"):
    return WebhookUrlValidationError(reason="non_https_scheme", detail="http: refused")  # type: ignore[arg-type]
  host = httpx.URL(raw_url).host
  if host.startswith("intranet."):
    return WebhookUrlValidationError(reason="private_address", detail="10.0.0.5")  # type: ignore[arg-type]
  return WebhookUrlValidationOk(hostname=host, resolved_addresses=["203.0.113.10"])


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
  async def validate(raw_url: str, resolvers: Any) -> Any:
    return guard(raw_url, resolvers)

  monkeypatch.setattr(settings, "API_BASE_URL", "https://example.test")
  monkeypatch.setattr(logo, "_logo_data_url_cache", {})
  monkeypatch.setattr(webhooks_service, "validate_webhook_url", validate)


def serve(monkeypatch: pytest.MonkeyPatch, status: int = 200, content: bytes = b"", content_type: str = "image/png") -> Fetch:
  fetch = Fetch(lambda _url: httpx.Response(status, headers={"content-type": content_type}, content=content))
  monkeypatch.setattr(fetch_module, "fetch", fetch)
  return fetch


class TestEmbeddableLogoUrl:
  async def test_no_logo_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = serve(monkeypatch)
    assert await embeddable_logo_url(None) is None
    assert await embeddable_logo_url("") is None
    assert fetch.calls == []

  async def test_a_data_url_is_already_embedded(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = serve(monkeypatch)
    assert await embeddable_logo_url("data:image/png;base64,AAAA") == "data:image/png;base64,AAAA"
    assert fetch.calls == []

  async def test_re_encodes_an_svg_logo_as_a_png(self, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, content=SVG_LOGO, content_type="image/svg+xml")
    image = png_of(await embeddable_logo_url("https://example.test/logo.svg"))
    # Rasterised at 288 dpi: four times the SVG's 120x40 CSS pixels at 72 dpi, and only the SVG itself.
    assert image.size == (480, 160)
    assert image.mode == "RGBA"
    assert image.getpixel((0, 0)) == image.getpixel((479, 159)) == (26, 26, 26, 255)

  async def test_keeps_an_svg_logo_background_transparent(self, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, content=SVG_VIEWBOX_LOGO, content_type="image/svg+xml")
    image = png_of(await embeddable_logo_url("https://example.test/mark.svg"))
    assert image.size == (240, 120)
    assert image.getpixel((0, 0)) == (0, 0, 0, 0)
    assert image.getpixel((120, 60)) == (255, 0, 0, 255)

  async def test_drops_an_svg_past_sharps_pixel_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, content=b'<svg xmlns="http://www.w3.org/2000/svg" width="100000" height="100000"/>', content_type="image/svg+xml")
    assert await embeddable_logo_url("https://cdn.example.org/huge.svg") is None

  async def test_an_svg_reaches_nothing_beyond_its_own_bytes(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    import http.server
    import threading

    requests: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
      def do_GET(self) -> None:
        requests.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.end_headers()
        self.wfile.write(raster("PNG", (4, 4)))

      def log_message(self, *_args: Any) -> None:
        pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    local = tmp_path / "secret.png"
    local.write_bytes(raster("PNG", (4, 4)))
    base = f"http://127.0.0.1:{server.server_port}"
    svg = "".join(
      [
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="120" height="40">',
        f'<style>@import url("{base}/import.css");</style>',
        f'<image href="{base}/internal-metadata" width="10" height="10"/>',
        f'<image xlink:href="{base}/xlink" width="10" height="10"/>',
        f'<image href="file://{local}" width="10" height="10"/>',
        '<rect x="20" width="100" height="40" fill="#1a1a1a"/></svg>',
      ]
    ).encode()
    try:
      serve(monkeypatch, content=svg, content_type="image/svg+xml")
      image = png_of(await embeddable_logo_url("https://example.test/ssrf.svg"))
    finally:
      server.shutdown()
    assert requests == []
    assert image.size == (480, 160)
    # The file: image is not drawn either: its corner stays transparent.
    assert image.getpixel((0, 0)) == (0, 0, 0, 0)

  async def test_decodes_a_raster_served_as_svg_by_its_bytes(self, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, content=raster("PNG"), content_type="image/svg+xml")
    image = png_of(await embeddable_logo_url("https://cdn.example.org/mislabelled.svg"))
    assert image.size == (120, 40)
    assert image.getpixel((0, 0)) == (26, 26, 26)

  async def test_sniffs_an_svg_behind_a_byte_order_mark(self, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, content=b"\xef\xbb\xbf\n" + SVG_LOGO, content_type="application/octet-stream")
    assert png_of(await embeddable_logo_url("https://example.test/bom.svg")).size == (480, 160)

  async def test_a_stalled_body_read_times_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
    class Stalled(httpx.AsyncByteStream):
      async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"\x89PNG"
        await anyio.sleep_forever()

    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200, headers={"content-type": "image/png"}, stream=Stalled())))
    monkeypatch.setattr(fetch_module, "_shared_client", lambda: client)
    monkeypatch.setattr(logo, "LOGO_FETCH_TIMEOUT_MS", 50)
    with anyio.fail_after(5):
      assert await embeddable_logo_url("https://cdn.example.org/slow.png") is None
      assert await embeddable_logo_url("https://example.test/storage/logos/slow.png") == "https://example.test/storage/logos/slow.png"
    await client.aclose()

  async def test_re_encodes_a_webp_logo_as_a_png(self, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, content=raster("WEBP"), content_type="image/webp")
    assert png_of(await embeddable_logo_url("https://cdn.example.org/logo.webp")).size == (120, 40)

  async def test_shrinks_a_large_logo_to_fit_600_px_and_never_enlarges(self, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, content=raster("PNG", (1800, 600)))
    assert png_of(await embeddable_logo_url("https://cdn.example.org/big.png")).size == (600, 200)

  async def test_renders_without_a_logo_when_the_guard_refuses_the_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = serve(monkeypatch, content=raster("PNG"))
    assert await embeddable_logo_url("https://intranet.example.org/logo.png") is None
    assert await embeddable_logo_url("http://cdn.example.org/logo.png") is None
    assert fetch.calls == []

  async def test_keeps_a_storage_origin_url_on_a_transient_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, status=503)
    assert await embeddable_logo_url("https://example.test/storage/logos/a.png") == "https://example.test/storage/logos/a.png"

  async def test_drops_a_remote_url_on_a_transient_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, status=503)
    assert await embeddable_logo_url("https://cdn.example.org/a.png") is None

  async def test_drops_an_undecodable_body_off_the_storage_origin(self, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, content=b"not an image", content_type="image/png")
    assert await embeddable_logo_url("https://cdn.example.org/broken.png") is None

  async def test_caches_a_success_and_retries_a_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
    ok = serve(monkeypatch, content=raster("PNG"))
    first = await embeddable_logo_url("https://cdn.example.org/cached.png")
    assert await embeddable_logo_url("https://cdn.example.org/cached.png") == first
    assert len(ok.calls) == 1
    failing = serve(monkeypatch, status=503)
    await embeddable_logo_url("https://cdn.example.org/flaky.png")
    await embeddable_logo_url("https://cdn.example.org/flaky.png")
    assert len(failing.calls) == 2

  async def test_concurrent_renders_of_one_logo_share_one_fetch(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = serve(monkeypatch, content=raster("PNG"))
    results: list[str | None] = []

    async def render() -> None:
      results.append(await embeddable_logo_url("https://cdn.example.org/shared.png"))

    async with anyio.create_task_group() as tg:
      for _ in range(3):
        tg.start_soon(render)
    assert len(fetch.calls) == 1
    assert len(set(results)) == 1 and results[0] is not None
