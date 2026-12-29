"""Ports of src/extensions/general/woocommerce/__tests__/api-client.test.ts (17), credentials.test.ts (8) and
order-currency.test.ts (8)."""

import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from api.common.abort import AbortSignal
from api.settings import settings
from api.tests.webshops.shopify_fakes import ShopifyHttp as StoreHttp
from api.tests.webshops.shopify_fakes import json_response
from api.webhooks.service import WebhookUrlValidationError
from api.woocommerce import api_client
from api.woocommerce.api_client import (
  INVALID_STORE_URL_CODE,
  STORE_FIREWALL_CODE,
  UNSAFE_STORE_URL_CODE,
  WooCommerceApiError,
  WooCredentials,
  is_revoked_credentials_error,
  list_order_refunds,
  list_orders_page,
  normalize_store_url,
  wc_get,
  woo_user_agent,
)
from api.woocommerce.credentials import decrypt_credential, encrypt_credential, is_woocommerce_configured
from api.woocommerce.order_currency import decode_currency_entities, is_known_currency_code, resolve_order_currency


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> StoreHttp:
  return StoreHttp(monkeypatch)


@pytest.fixture
def creds() -> WooCredentials:
  return WooCredentials(store_url="https://shop.example.se", consumer_key="ck_test", consumer_secret="cs_test")


def refunds(start_id: int, count: int) -> httpx.Response:
  return json_response([{"id": start_id + i, "amount": "10.00", "reason": "", "date_created_gmt": "2026-08-01T10:00:00"} for i in range(count)])


def refusal(status: int, code: str, message: str | None = None) -> httpx.Response:
  return json_response({"code": code, **({"message": message} if message else {})}, status)


def firewall() -> httpx.Response:
  """A Cloudflare-style refusal: HTML page, no WooCommerce JSON code."""
  page = "<!DOCTYPE html><html><head><title>Attention Required! | Cloudflare</title></head><body>blocked</body></html>"
  headers = {"Content-Type": "text/html; charset=UTF-8", "Server": "cloudflare", "CF-RAY": "8a1b2c3d4e5f6789-ARN"}
  return httpx.Response(403, text=page, headers=headers)


def headers_of(http: StoreHttp, call: int) -> dict[str, str]:
  return http.calls[call][1]["headers"]


def query_of(http: StoreHttp, call: int) -> dict[str, list[str]]:
  return parse_qs(urlsplit(http.calls[call][0]).query)


async def failure(creds: WooCredentials) -> WooCommerceApiError:
  with pytest.raises(WooCommerceApiError) as caught:
    await wc_get(creds, "/orders")
  return caught.value


@pytest.mark.asyncio
class TestOutboundUrlGuard:
  async def test_basic_auth_no_redirect_following_and_the_dns_check_runs_per_request(self, http: StoreHttp, creds: WooCredentials) -> None:
    http.queue(json_response([{"id": 1}]))
    assert await wc_get(creds, "/orders", {"per_page": "1"}) == [{"id": 1}]
    url, init = http.calls[0]
    assert url == "https://shop.example.se/wp-json/wc/v3/orders?per_page=1"
    assert init["redirect"] == "manual"
    assert init["headers"]["Authorization"] == "Basic Y2tfdGVzdDpjc190ZXN0"
    assert isinstance(init["signal"], AbortSignal)
    assert http.validated == [url]

  @pytest.mark.parametrize("store_url", ["http://shop.example.se", "https://10.0.0.5", "https://localhost:8080", "not a url"])
  async def test_refuses_a_stored_url_that_no_longer_normalises_before_any_fetch(self, http: StoreHttp, creds: WooCredentials, store_url: str) -> None:
    creds.store_url = store_url
    error = await failure(creds)
    assert (error.woo_code, error.status) == (INVALID_STORE_URL_CODE, 0)
    assert "reconnect the store" in error.message
    assert (http.calls, http.validated) == ([], [])

  async def test_canonicalises_a_cosmetically_different_stored_url(self, http: StoreHttp, creds: WooCredentials) -> None:
    http.queue(json_response([]))
    creds.store_url = "https://Shop.Example.se/"
    await wc_get(creds, "/orders")
    assert http.calls[0][0] == "https://shop.example.se/wp-json/wc/v3/orders"

  async def test_refuses_a_public_hostname_that_resolves_to_a_private_address_without_retrying(self, http: StoreHttp, creds: WooCredentials) -> None:
    detail = "Resolved address 10.1.2.3 for shop.example.se is not publicly routable (private_address)."
    http.verdict = WebhookUrlValidationError(reason="private_address", detail=detail)
    error = await failure(creds)
    assert error.woo_code == UNSAFE_STORE_URL_CODE
    assert "10.1.2.3" in error.message
    assert error.diagnostics == {"guardReason": "private_address"}
    # No socket was opened and the backoff schedule was not spent.
    assert (http.calls, len(http.validated), http.waits) == ([], 1, [])

  async def test_a_redirect_from_the_store_is_a_failure_not_a_hop_and_is_not_retried(self, http: StoreHttp, creds: WooCredentials) -> None:
    http.queue(httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/"}))
    error = await failure(creds)
    assert error.woo_code == UNSAFE_STORE_URL_CODE
    assert "redirects are never followed" in error.message
    assert len(http.calls) == 1

  async def test_falls_back_to_query_string_credentials_on_a_401(self, http: StoreHttp, creds: WooCredentials) -> None:
    http.queue(refusal(401, "woocommerce_rest_cannot_view"), json_response([{"id": 7}]))
    assert await wc_get(creds, "/orders") == [{"id": 7}]
    assert query_of(http, 1) == {"consumer_key": ["ck_test"], "consumer_secret": ["cs_test"]}
    assert http.calls[1][1]["redirect"] == "manual"


@pytest.mark.asyncio
class TestFirewallsAndHeaderStrippingHosts:
  async def test_sends_an_identifying_user_agent(self, http: StoreHttp, creds: WooCredentials) -> None:
    http.queue(json_response([]))
    await wc_get(creds, "/orders")
    assert headers_of(http, 0)["User-Agent"] == woo_user_agent()
    # The probe-failure copy tells the merchant to allow this name.
    assert woo_user_agent().startswith("Fortknox-WooCommerce/1.0 (+http")

  async def test_tags_an_html_403_as_a_firewall_refusal_and_does_not_resend_the_keys_in_a_url(self, http: StoreHttp, creds: WooCredentials) -> None:
    http.queue(firewall())
    error = await failure(creds)
    assert (error.status, error.woo_code) == (403, STORE_FIREWALL_CODE)
    assert error.diagnostics == {
      "bodyKind": "html",
      "server": "cloudflare",
      "cfRay": "8a1b2c3d4e5f6789-ARN",
      "cfMitigated": None,
      "htmlTitle": "Attention Required! | Cloudflare",
      "queryAuth": False,
    }
    # No query-string retry: the same wall would only see the keys in a URL.
    assert len(http.calls) == 1
    # Never read as a revoked key: the keys never reached WooCommerce.
    assert not is_revoked_credentials_error(error)

  async def test_a_cloudflare_bot_challenge_is_a_firewall_refusal_even_with_a_json_body(self, http: StoreHttp, creds: WooCredentials) -> None:
    http.queue(httpx.Response(403, json={"code": "blocked"}, headers={"cf-mitigated": "challenge"}))
    error = await failure(creds)
    assert error.woo_code == STORE_FIREWALL_CODE
    assert error.diagnostics["cfMitigated"] == "challenge"

  async def test_falls_back_on_403_cannot_view_and_remembers_it_for_the_run(self, http: StoreHttp, creds: WooCredentials) -> None:
    http.queue(refusal(403, "woocommerce_rest_cannot_view", "Sorry, you cannot list resources."), json_response([{"id": 7}]), json_response([{"id": 8}]))
    assert await wc_get(creds, "/orders") == [{"id": 7}]
    assert creds.auth_mode == "query"
    assert query_of(http, 1)["consumer_key"] == ["ck_test"]
    assert "Authorization" not in headers_of(http, 1)
    assert headers_of(http, 1)["User-Agent"] == woo_user_agent()
    # The next call of the same run goes straight to the mode that worked.
    assert await wc_get(creds, "/orders", {"page": "2"}) == [{"id": 8}]
    assert len(http.calls) == 3
    assert query_of(http, 2) == {"page": ["2"], "consumer_key": ["ck_test"], "consumer_secret": ["cs_test"]}

  async def test_a_key_refused_in_both_modes_is_revoked(self, http: StoreHttp, creds: WooCredentials) -> None:
    http.queue(*(refusal(401, "woocommerce_rest_authentication_error", "Consumer key is invalid.") for _ in range(2)))
    error = await failure(creds)
    assert (error.status, error.woo_code) == (401, "woocommerce_rest_authentication_error")
    assert error.message == "WooCommerce API 401: Consumer key is invalid."
    assert (error.diagnostics["bodyKind"], error.diagnostics["queryAuth"]) == ("json", True)
    assert is_revoked_credentials_error(error)

  async def test_never_puts_the_secret_into_the_error(self, http: StoreHttp, creds: WooCredentials) -> None:
    http.queue(refusal(401, "woocommerce_rest_cannot_view"), firewall())
    error = await failure(creds)
    assert query_of(http, 1)["consumer_secret"] == ["cs_test"]
    assert "cs_test" not in json.dumps([error.message, error.diagnostics])


@pytest.mark.asyncio
class TestRetries:
  async def test_backs_off_on_a_busy_host_and_then_reports_its_status(self, http: StoreHttp, creds: WooCredentials) -> None:
    http.queue(httpx.Response(503, text="busy"), json_response([]))
    assert await wc_get(creds, "/orders") == []
    http.queue(*(httpx.Response(503, text="busy") for _ in range(3)))
    error = await failure(creds)
    assert (error.status, error.woo_code, error.diagnostics["bodyKind"]) == (503, None, "text")
    assert http.waits == [1_000, 1_000, 3_000]

  async def test_a_network_failure_is_retried_and_then_reported_as_status_0(self, http: StoreHttp, creds: WooCredentials) -> None:
    http.queue(*(httpx.ConnectError("boom") for _ in range(3)))
    error = await failure(creds)
    assert (error.status, error.message) == (0, "WooCommerce request failed: boom")
    assert http.waits == [1_000, 3_000]


@pytest.mark.asyncio
class TestStoreInfo:
  def queue_store(self, http: StoreHttp, *, settings_: Any = (), status: Any = None) -> None:
    http.queue(json_response([{"id": 1}]), json_response(list(settings_)), json_response(status or {}), json_response({"name": "Butiken"}))

  async def test_sends_the_user_agent_on_every_probe(self, http: StoreHttp, creds: WooCredentials) -> None:
    self.queue_store(http)
    await api_client.test_connection_and_fetch_store_info(creds)
    assert [headers_of(http, call)["User-Agent"] for call in range(4)] == [woo_user_agent()] * 4

  async def test_routes_the_public_title_probe_through_the_guard(self, http: StoreHttp, creds: WooCredentials) -> None:
    self.queue_store(http)
    assert (await api_client.test_connection_and_fetch_store_info(creds)).name == "Butiken"
    url, init = http.calls[3]
    assert url == "https://shop.example.se/wp-json/"
    assert init["redirect"] == "manual"
    # The title probe is public: no keys.
    assert "Authorization" not in init["headers"]
    assert len(http.validated) == 4

  @pytest.mark.parametrize(("value", "included"), [("yes", True), ("no", False)])
  async def test_reads_the_currency_the_tax_setting_and_the_version(self, http: StoreHttp, creds: WooCredentials, value: str, included: bool) -> None:
    settings_ = [{"id": "woocommerce_currency", "value": "sek"}, {"id": "woocommerce_prices_include_tax", "value": value}]
    self.queue_store(http, settings_=settings_, status={"environment": {"version": "9.9.5"}})
    info = await api_client.test_connection_and_fetch_store_info(creds)
    assert (info.currency, info.prices_include_tax, info.wc_version) == ("SEK", included, "9.9.5")

  async def test_only_the_order_probe_decides(self, http: StoreHttp, creds: WooCredentials) -> None:
    http.queue(json_response([]), refusal(404, "rest_no_route"), json_response(None), httpx.Response(500))
    info = await api_client.test_connection_and_fetch_store_info(creds)
    assert (info.name, info.currency, info.prices_include_tax, info.wc_version) == (None, None, None, None)
    http.queue(refusal(404, "rest_no_route"))
    with pytest.raises(WooCommerceApiError):
      await api_client.test_connection_and_fetch_store_info(creds)


@pytest.mark.asyncio
class TestOrderPages:
  async def test_asks_for_the_oldest_modified_first_in_utc(self, http: StoreHttp, creds: WooCredentials) -> None:
    http.queue(json_response([]))
    assert await list_orders_page(creds, modified_after="2026-09-01T00:00:00.000Z", page=2) == []
    assert http.calls[0][0].startswith("https://shop.example.se/wp-json/wc/v3/orders?modified_after=2026-09-01T00%3A00%3A00.000Z&dates_are_gmt=true")
    query = {key: value for key, [value] in query_of(http, 0).items()}
    assert (query["status"], query["orderby"], query["order"], query["per_page"], query["page"]) == ("any", "modified", "asc", "100", "2")


@pytest.mark.asyncio
class TestListOrderRefunds:
  async def test_ends_on_an_empty_page_not_a_short_one(self, http: StoreHttp, creds: WooCredentials) -> None:
    http.queue(refunds(1, 50), refunds(51, 50), json_response([]))
    assert len(await list_order_refunds(creds, 42)) == 100
    assert len(http.calls) == 3
    assert urlsplit(http.calls[0][0]).path == "/wp-json/wc/v3/orders/42/refunds"

  async def test_stops_when_a_host_ignoring_page_repeats_the_same_rows(self, http: StoreHttp, creds: WooCredentials) -> None:
    http.queue(refunds(1, 100), refunds(1, 100))
    assert len(await list_order_refunds(creds, 42)) == 100
    assert len(http.calls) == 2

  async def test_raises_instead_of_returning_a_partial_list_when_the_page_cap_is_exhausted(self, http: StoreHttp, creds: WooCredentials) -> None:
    # Ten full pages of fresh rows: a partial return would let the sync cursor pass unseen refunds.
    http.queue(*(refunds(page * 1000, 100) for page in range(1, 11)))
    with pytest.raises(WooCommerceApiError, match="Refund pagination cap exceeded"):
      await list_order_refunds(creds, 42)
    assert [query_of(http, call)["page"] for call in range(10)] == [[str(page)] for page in range(1, 11)]


class TestCredentialCodec:
  @pytest.fixture(autouse=True)
  def _key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY", "test-key")

  def test_round_trips_a_consumer_key(self) -> None:
    ciphertext = encrypt_credential("ck_1234567890abcdef")
    assert "ck_1234567890abcdef" not in ciphertext
    assert decrypt_credential(ciphertext) == "ck_1234567890abcdef"

  def test_uses_a_fresh_iv_per_encryption(self) -> None:
    assert encrypt_credential("cs_secret") != encrypt_credential("cs_secret")

  def test_rejects_tampered_ciphertext(self) -> None:
    ciphertext = encrypt_credential("cs_secret")
    with pytest.raises(Exception):  # noqa: B017 - as the TS: any failure
      decrypt_credential(ciphertext[:-2] + ("BB" if ciphertext.endswith("AA") else "AA"))

  def test_requires_the_env_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY", "")
    assert is_woocommerce_configured() is False
    with pytest.raises(RuntimeError, match="WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY"):
      encrypt_credential("x")


class TestNormalizeStoreUrl:
  def test_normalizes_bare_domains_case_and_trailing_slashes(self) -> None:
    assert normalize_store_url("MinButik.se") == "https://minbutik.se"
    assert normalize_store_url("https://Shop.Example.se/") == "https://shop.example.se"
    assert normalize_store_url("  https://shop.example.se  ") == "https://shop.example.se"

  def test_keeps_subdirectory_installs(self) -> None:
    assert normalize_store_url("https://example.se/butik/") == "https://example.se/butik"

  @pytest.mark.parametrize(
    "host",
    [
      "localhost",
      "foo.localhost",
      "intranet.local",
      "db.internal",
      "127.0.0.1",
      "10.0.0.5",
      "172.20.1.1",
      "192.168.1.10",
      "169.254.169.254",
      "[::1]",
      "2130706433",
    ],
  )
  def test_refuses_private_and_internal_hosts(self, host: str) -> None:
    assert normalize_store_url(f"https://{host}") is None

  @pytest.mark.parametrize(
    "value", ["http://insecure.se", "https://user:pass@shop.se", "https://shop.se/?a=1", "https://shop.se/#frag", "not a url at all", ""]
  )
  def test_refuses_http_credentials_queries_and_garbage(self, value: str) -> None:
    assert normalize_store_url(value) is None


class TestOrderCurrency:
  def test_decodes_decimal_hex_and_the_named_entities_of_the_symbol_table(self) -> None:
    decoded = {"&#107;&#114;": "kr", "&#x6b;&#X72;": "kr", "&euro;": "€", "&pound;": "£", "SEK": "SEK"}
    assert {value: decode_currency_entities(value) for value in decoded} == decoded

  @pytest.mark.parametrize("value", ["&bogus;", "&#0;", "&#99999999;", f"&#{'9' * 5000};"])
  def test_leaves_unknown_or_out_of_range_entities_alone(self, value: str) -> None:
    assert decode_currency_entities(value) == value

  def test_knows_iso_codes_and_nothing_else(self) -> None:
    assert is_known_currency_code("SEK")
    assert is_known_currency_code("EUR")
    assert not any(is_known_currency_code(code) for code in ("sek", "KR", "ABC", "&#107;&#114;"))

  @pytest.mark.parametrize(("raw", "store"), [("kr", "NOK"), ("&#36;", "USD"), ("&euro;", "EUR")])
  def test_maps_a_store_symbol_to_the_store_currency(self, raw: str, store: str) -> None:
    assert resolve_order_currency(raw, store) == store

  @pytest.mark.parametrize(
    ("raw", "store"),
    [
      # DKK and ISK are "kr." in WooCommerce's table, not Intl's "kr" or "DKK".
      ("kr.", "DKK"),
      (" KR. ", "DKK"),
      ("kr.", "ISK"),
      ("&#107;&#114;", "NOK"),
      ("&pound;", "GBP"),
      ("&#122;&#322;", "PLN"),
      ("&#67;&#72;&#70;", "CHF"),
    ],
  )
  def test_accepts_woocommerces_own_symbol_for_the_store_currency(self, raw: str, store: str) -> None:
    assert resolve_order_currency(raw, store) == store

  @pytest.mark.parametrize(("raw", "store"), [("kr.", "SEK"), ("kr.", "NOK"), ("&#122;&#322;", "SEK")])
  def test_refuses_another_currencys_woocommerce_symbol(self, raw: str, store: str) -> None:
    assert resolve_order_currency(raw, store) is None

  @pytest.mark.parametrize(("raw", "store"), [("&euro;", "SEK"), ("$", "SEK"), ("kr", "EUR")])
  def test_never_lends_the_store_currency_to_another_symbol(self, raw: str, store: str) -> None:
    assert resolve_order_currency(raw, store) is None

  @pytest.mark.parametrize(("raw", "store"), [(None, "SEK"), (12, "SEK"), ("", "SEK"), ("kr", "kr"), ("kr", ""), ("kr", None)])
  def test_refuses_non_strings_and_an_unusable_store_currency(self, raw: object, store: object) -> None:
    assert resolve_order_currency(raw, store) is None
