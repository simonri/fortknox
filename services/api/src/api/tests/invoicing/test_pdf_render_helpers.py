"""Port of src/lib/invoices/__tests__/pdf-render-helpers.test.ts (22 cases): prepare_invoice_pdf_render
(api.invoices.pdf_render_helpers, ported early by invoicing.api.01).

Issue #772 ("Logotyp kommer inte med på fakturor"): the PDF renderer only decodes JPG/PNG while logo uploads accept
SVG and WebP, so the logo is fetched and re-encoded to a PNG data URL. As the TS did, the transport (api.common.fetch's
fetch, the TS's global fetch) and the outbound URL guard's DNS validator (validate_webhook_url) are faked, and the
real image pipeline (Pillow, WeasyPrint for SVG) runs. The deployment's own storage origin (FORTKNOX_API_BASE_URL,
the TS's NEXT_PUBLIC_SUPABASE_URL) is https://example.test. The invoice-fonts bucket is a fake file storage.
"""

import base64
import io
from pathlib import Path
from typing import Any

import httpx
import pytest
from api.common import fetch as fetch_module
from api.common import file_storage as file_storage_module
from api.common.abort import AbortSignal
from api.common.pdf import logo
from api.invoices import pdf_render_helpers
from api.invoices.payment_accounts import InvoicePaymentAccountMissingError
from api.invoices.pdf_render_helpers import prepare_invoice_pdf_render
from api.settings import settings
from api.tests.fixtures.accounted_rows import make_company_settings
from api.webhooks import service as webhooks_service
from api.webhooks.service import WebhookUrlValidationError, WebhookUrlValidationOk
from PIL import Image

pytestmark = pytest.mark.asyncio

STORAGE_ORIGIN = "https://example.test"
PNG_DATA_URL_PREFIX = "data:image/png;base64,"
SVG_LOGO = (
  b'<svg xmlns="http://www.w3.org/2000/svg" width="120" height="40">'
  + b'<rect width="120" height="40" fill="#1a1a1a"/>'
  + b'<text x="8" y="26" fill="#fff" font-size="18">ACME</text></svg>'
)
SOURCE_SANS = Path(pdf_render_helpers.__file__).parents[1] / "common/pdf/fonts/SourceSans3-Regular.ttf"


def raster_logo(fmt: str) -> bytes:
  """The TS's sharp(SVG_LOGO).webp()/.png(): the same 120x40 logo, raster."""
  out = io.BytesIO()
  Image.new("RGB", (120, 40), "#1a1a1a").save(out, format=fmt)
  return out.getvalue()


class Recorder:
  """vi.fn(): records each call's arguments and answers `answer(*args)`, raising `error` when set."""

  def __init__(self, answer: Any = None, error: BaseException | None = None) -> None:
    self.calls: list[tuple[Any, ...]] = []
    self.answer = answer
    self.error = error

  async def __call__(self, *args: Any) -> Any:
    self.calls.append(args)
    if self.error is not None:
      raise self.error
    return self.answer(*args) if self.answer is not None else None


class ClosableResponse(httpx.Response):
  """A response that records the body being discarded (the TS's body.cancel)."""

  closed_by_caller = False

  async def aclose(self) -> None:
    self.closed_by_caller = True
    await super().aclose()


def guard_public_by_default(raw_url: str, _resolvers: Any) -> Any:
  """https hosts resolve to a public address; plain http is refused like the real guard does."""
  if not raw_url.startswith("https:"):
    return WebhookUrlValidationError(reason="non_https_scheme", detail="http: refused")  # type: ignore[arg-type]
  return WebhookUrlValidationOk(hostname=httpx.URL(raw_url).host, resolved_addresses=["203.0.113.10"])


@pytest.fixture
def guard(monkeypatch: pytest.MonkeyPatch) -> Recorder:
  mock = Recorder(answer=guard_public_by_default)
  monkeypatch.setattr(webhooks_service, "validate_webhook_url", mock)
  return mock


@pytest.fixture(autouse=True)
def _render_env(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "API_BASE_URL", STORAGE_ORIGIN)
  monkeypatch.setattr(logo, "_logo_data_url_cache", {})
  monkeypatch.setattr(pdf_render_helpers, "_invalid_custom_font_paths", set())


def stub_fetch(monkeypatch: pytest.MonkeyPatch, answer: Any = None, error: BaseException | None = None) -> Recorder:
  mock = Recorder(answer=answer, error=error)
  monkeypatch.setattr(fetch_module, "fetch", mock)
  return mock


def fetch_once(monkeypatch: pytest.MonkeyPatch, content: bytes, content_type: str) -> Recorder:
  return stub_fetch(monkeypatch, lambda url, init: httpx.Response(200, headers={"content-type": content_type}, content=content))


def assert_valid_embedded_png(logo_url: str | None) -> None:
  assert logo_url is not None and logo_url.startswith(PNG_DATA_URL_PREFIX)
  image = Image.open(io.BytesIO(base64.b64decode(logo_url[len(PNG_DATA_URL_PREFIX) :])))
  assert image.format == "PNG"


class TestLogoResolution:
  async def test_renders_only_the_payment_account_matching_the_invoice_currency(self, guard: Recorder) -> None:
    eur = {
      "bank_name": "EUR Bank",
      "clearing_number": None,
      "account_number": None,
      "bankgiro": None,
      "plusgiro": None,
      "swish": None,
      "iban": "SE0022222222222222222222",
      "bic": "EURRSESS",
    }
    company = make_company_settings(iban="SE0011111111111111111111", invoice_payment_accounts={"EUR": eur})
    resolved = (await prepare_invoice_pdf_render(company, "EUR")).company
    assert (resolved["bank_name"], resolved["iban"], resolved["bankgiro"]) == ("EUR Bank", "SE0022222222222222222222", None)

  async def test_rejects_a_foreign_currency_pdf_without_a_usable_payment_account(self, guard: Recorder) -> None:
    with pytest.raises(InvoicePaymentAccountMissingError) as refused:
      await prepare_invoice_pdf_render(make_company_settings(invoice_payment_accounts={}), "EUR")
    assert (refused.value.code, refused.value.currency) == ("INVOICE_SEND_PAYMENT_ACCOUNT_MISSING", "EUR")

  async def test_renders_non_payable_foreign_documents_without_requiring_an_account_or_leaking_sek_details(self, guard: Recorder) -> None:
    company = make_company_settings(iban="SE0011111111111111111111", invoice_payment_accounts={})
    resolved = (await prepare_invoice_pdf_render(company, "EUR", payment_account_required=False)).company
    assert (resolved["iban"], resolved["bankgiro"]) == (None, None)

  async def test_embeds_an_svg_logo_as_a_png_data_url(self, guard: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = fetch_once(monkeypatch, SVG_LOGO, "image/svg+xml")
    resolved = (await prepare_invoice_pdf_render(make_company_settings(logo_url="https://example.test/svg-logo-1.svg"))).company

    # Fetch is bounded by an abort timeout, redirects disabled so the host can't bounce us elsewhere.
    assert fetch.calls[0][0] == "https://example.test/svg-logo-1.svg"
    assert isinstance(fetch.calls[0][1]["signal"], AbortSignal)
    assert fetch.calls[0][1]["redirect"] == "manual"
    # Our own storage origin skips the DNS guard (it may be private on self-host).
    assert guard.calls == []
    assert_valid_embedded_png(resolved["logo_url"])

  async def test_embeds_a_logo_from_a_public_https_host_once_the_dns_guard_passes(self, guard: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = fetch_once(monkeypatch, SVG_LOGO, "image/svg+xml")
    url = "https://cdn.example.org/public-logo-1.svg"
    resolved = (await prepare_invoice_pdf_render(make_company_settings(logo_url=url))).company

    assert guard.calls == [(url, None)]
    assert (fetch.calls[0][0], fetch.calls[0][1]["redirect"]) == (url, "manual")
    assert_valid_embedded_png(resolved["logo_url"])

  async def test_renders_without_a_logo_when_the_logo_host_resolves_to_a_private_address(self, guard: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    guard.answer = lambda url, resolvers: WebhookUrlValidationError(
      reason="private_address", detail="Resolved address 10.0.0.9 for intranet.example.org is not publicly routable (private_address)."
    )
    fetch = stub_fetch(monkeypatch)
    resolved = (await prepare_invoice_pdf_render(make_company_settings(logo_url="https://intranet.example.org/logo.png"))).company

    # Refused means refused: no socket, and the renderer is not handed the URL either.
    assert fetch.calls == []
    assert resolved["logo_url"] is None

  async def test_renders_without_a_logo_for_a_plain_http_url_off_the_storage_origin(self, guard: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = stub_fetch(monkeypatch)
    resolved = (await prepare_invoice_pdf_render(make_company_settings(logo_url="http://cdn.example.org/http-logo.png"))).company
    assert fetch.calls == []
    assert resolved["logo_url"] is None

  async def test_renders_without_a_logo_for_a_non_http_s_scheme(self, guard: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = stub_fetch(monkeypatch)
    resolved = (await prepare_invoice_pdf_render(make_company_settings(logo_url="file:///etc/hostname"))).company
    assert fetch.calls == []
    assert guard.calls == []
    assert resolved["logo_url"] is None

  async def test_renders_without_a_logo_when_the_host_answers_with_a_redirect_even_from_the_storage_origin(
    self, guard: Recorder, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    redirect = ClosableResponse(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})
    stub_fetch(monkeypatch, lambda url, init: redirect)
    resolved = (await prepare_invoice_pdf_render(make_company_settings(logo_url="https://example.test/redirecting-logo.png"))).company
    assert resolved["logo_url"] is None
    assert redirect.closed_by_caller

  async def test_drops_the_logo_instead_of_handing_the_renderer_a_remote_url_when_a_non_storage_host_fails(
    self, guard: Recorder, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    stub_fetch(monkeypatch, error=httpx.ConnectError("network down"))
    resolved = (await prepare_invoice_pdf_render(make_company_settings(logo_url="https://cdn.example.org/flaky-logo.png"))).company
    # The renderer's own fetch follows redirects with no guard; a tenant host that fails us and then redirects it
    # would reopen the hole.
    assert resolved["logo_url"] is None

  async def test_embeds_a_webp_logo_as_a_png_data_url(self, guard: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    fetch_once(monkeypatch, raster_logo("WEBP"), "image/webp")
    resolved = (await prepare_invoice_pdf_render(make_company_settings(logo_url="https://example.test/webp-logo-1.webp"))).company
    assert_valid_embedded_png(resolved["logo_url"])

  async def test_re_encodes_a_png_logo_to_an_embedded_data_url(self, guard: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    fetch_once(monkeypatch, raster_logo("PNG"), "image/png")
    resolved = (await prepare_invoice_pdf_render(make_company_settings(logo_url="https://example.test/png-logo-1.png"))).company
    assert_valid_embedded_png(resolved["logo_url"])

  async def test_falls_back_to_the_original_url_when_the_logo_fetch_is_not_ok(self, guard: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    stub_fetch(monkeypatch, lambda url, init: httpx.Response(404, content=b""))
    url = "https://example.test/missing-logo.png"
    resolved = (await prepare_invoice_pdf_render(make_company_settings(logo_url=url))).company
    # Unchanged: never worse than before (the renderer still fetches PNG/JPEG from our own storage).
    assert resolved["logo_url"] == url

  async def test_falls_back_to_the_original_url_when_the_fetch_throws(self, guard: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    stub_fetch(monkeypatch, error=httpx.ConnectError("network down"))
    url = "https://example.test/network-error-logo.png"
    resolved = (await prepare_invoice_pdf_render(make_company_settings(logo_url=url))).company
    assert resolved["logo_url"] == url

  async def test_falls_back_to_the_original_url_when_the_logo_exceeds_the_size_cap(self, guard: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    # A declared content-length over the cap is rejected before reading the body.
    fetch = stub_fetch(monkeypatch, lambda url, init: httpx.Response(200, headers={"content-length": str(11 * 1024 * 1024), "content-type": "image/png"}))
    url = "https://example.test/oversized-logo.png"
    resolved = (await prepare_invoice_pdf_render(make_company_settings(logo_url=url))).company
    assert len(fetch.calls) == 1
    assert resolved["logo_url"] == url

  async def test_does_not_fetch_when_no_logo_is_configured(self, guard: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = stub_fetch(monkeypatch)
    resolved = (await prepare_invoice_pdf_render(make_company_settings(logo_url=None))).company
    assert fetch.calls == []
    assert resolved["logo_url"] is None

  async def test_passes_through_an_already_embedded_data_url_without_fetching(self, guard: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = stub_fetch(monkeypatch)
    data_url = f"{PNG_DATA_URL_PREFIX}iVBORw0KGgo="
    resolved = (await prepare_invoice_pdf_render(make_company_settings(logo_url=data_url))).company
    assert fetch.calls == []
    assert resolved["logo_url"] == data_url

  async def test_still_returns_branding_alongside_the_resolved_company(self, guard: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    fetch_once(monkeypatch, SVG_LOGO, "image/svg+xml")
    company = make_company_settings(logo_url="https://example.test/branding-logo.svg", invoice_primary_color="#c2410c")
    assert (await prepare_invoice_pdf_render(company)).branding.primary_color == "#c2410c"


class FontBucket:
  """The invoice-fonts bucket (the TS's storage.from(...).download mock): `content` for every key, and the keys read."""

  def __init__(self, content: bytes | None = None) -> None:
    self.content = content
    self.reads: list[str] = []

  async def get(self, key: str) -> bytes | None:
    self.reads.append(key)
    return self.content


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> FontBucket:
  fake = FontBucket()
  monkeypatch.setattr(file_storage_module, "file_storage", lambda: fake)
  return fake


class TestInvoiceFonts:
  async def test_registers_a_bundled_font_before_returning_it_to_the_pdf_template(self, bucket: FontBucket) -> None:
    branding = (await prepare_invoice_pdf_render(make_company_settings(invoice_font_family="Source Sans 3"))).branding
    assert branding.font_family == "Source Sans 3"

  async def test_registers_a_valid_stored_custom_font_under_an_isolated_render_family(self, bucket: FontBucket) -> None:
    bucket.content = SOURCE_SANS.read_bytes()
    company = make_company_settings(invoice_font_family="Custom", invoice_custom_font_path="company-1/invoice-font-1.ttf")
    extras = await prepare_invoice_pdf_render(company)
    assert extras.branding.font_family is not None
    assert extras.branding.font_family.startswith("InvoiceCustom-")
    assert len(extras.branding.font_family) == len("InvoiceCustom-") + 12
    assert all(c in "0123456789abcdef" for c in extras.branding.font_family[len("InvoiceCustom-") :])
    assert bucket.reads == ["invoice-fonts/company-1/invoice-font-1.ttf"]

  async def test_falls_back_to_helvetica_when_a_custom_font_cannot_be_parsed(self, bucket: FontBucket) -> None:
    bucket.content = bytes([0x00, 0x01, 0x00, 0x00, 0xFF, 0xFF])
    company = make_company_settings(invoice_font_family="Custom", invoice_custom_font_path="company-1/invoice-font-2.ttf")
    assert (await prepare_invoice_pdf_render(company)).branding.font_family == "Helvetica"

  async def test_does_not_download_a_custom_font_from_another_company_path(self, bucket: FontBucket) -> None:
    company = make_company_settings(invoice_font_family="Custom", invoice_custom_font_path="company-2/invoice-font-3.ttf")
    assert (await prepare_invoice_pdf_render(company)).branding.font_family == "Helvetica"
    assert bucket.reads == []
