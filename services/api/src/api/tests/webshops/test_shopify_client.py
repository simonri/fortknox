"""Ports of src/extensions/general/shopify/__tests__/api-client.test.ts (34), order-contact.test.ts (7) and
connect-failure.test.ts (7)."""

import re
from typing import Any, get_args

import httpx
import pytest
from api.shopify import api_client
from api.shopify.api_client import (
  INVALID_SHOP_DOMAIN_CODE,
  SHOPIFY_API_VERSION,
  SHOPIFY_PAGE_SIZE,
  UNSAFE_SHOP_URL_CODE,
  ShopifyApiError,
  ShopifyConnectError,
  ShopifyConnectFailureKind,
  ShopifyOrderContact,
  ShopifySession,
  exchange_access_token,
  fetch_granted_scopes,
  fetch_order_contact,
  is_revoked_credentials_error,
  list_orders_page,
  normalize_shop_domain,
  shopify_graphql,
)
from api.shopify.connect_failure import connect_failure_message, connect_failure_status
from api.shopify.credentials import ShopifyCredentials
from api.shopify.types import ShopifyShopInfo
from api.tests.webshops.shopify_fakes import ShopifyHttp, json_response
from api.webhooks.service import WebhookUrlValidationError

CREDS = ShopifyCredentials(shop_domain="minbutik.myshopify.com", client_id="client-id", client_secret="client-secret")
SESSION = ShopifySession(shop_domain="minbutik.myshopify.com", access_token="token-1")
WINDOW = "2026-05-01T00:00:00.000Z"


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> ShopifyHttp:
  return ShopifyHttp(monkeypatch)


def denied(message: str = "Access denied") -> httpx.Response:
  return json_response({"errors": [{"message": message, "extensions": {"code": "ACCESS_DENIED"}}]})


class TestNormalizeShopDomain:
  @pytest.mark.parametrize(
    "value", ["minbutik.myshopify.com", "  MinButik.MyShopify.com  ", "https://minbutik.myshopify.com", "https://minbutik.myshopify.com/admin"]
  )
  def test_accepts_the_full_domain_in_any_casing_with_or_without_scheme(self, value: str) -> None:
    assert normalize_shop_domain(value) == "minbutik.myshopify.com"

  def test_expands_a_bare_store_handle(self) -> None:
    assert normalize_shop_domain("minbutik") == "minbutik.myshopify.com"

  @pytest.mark.parametrize("value", ["https://admin.shopify.com/store/minbutik", "admin.shopify.com/store/minbutik/settings/apps"])
  def test_accepts_a_pasted_admin_url(self, value: str) -> None:
    assert normalize_shop_domain(value) == "minbutik.myshopify.com"

  @pytest.mark.parametrize("value", ["minbutik.se", "192.168.1.1", "https://evil.example.com/x.myshopify.com", "sub.domain.myshopify.com", ""])
  def test_rejects_anything_that_is_not_a_myshopify_host(self, value: str) -> None:
    assert normalize_shop_domain(value) is None

  def test_a_bare_word_expands_to_a_shopify_owned_host(self) -> None:
    assert normalize_shop_domain("localhost") == "localhost.myshopify.com"


@pytest.mark.asyncio
class TestExchangeAccessToken:
  async def test_posts_the_client_credentials_grant_and_returns_the_token(self, http: ShopifyHttp) -> None:
    http.queue(json_response({"access_token": "token-1", "expires_in": 86399}))
    assert await exchange_access_token(CREDS) == "token-1"
    url, init = http.calls[0]
    assert url == "https://minbutik.myshopify.com/admin/oauth/access_token"
    assert init["method"] == "POST"
    assert http.body() == {"client_id": "client-id", "client_secret": "client-secret", "grant_type": "client_credentials"}
    # Guarded transport: no redirect following, DNS check ran for this URL.
    assert init["redirect"] == "manual"
    assert http.validated == [url]

  async def test_classifies_a_non_retryable_4xx_as_revoked_credentials(self, http: ShopifyHttp) -> None:
    http.queue(json_response({"error": "invalid_client"}, 400))
    with pytest.raises(ShopifyApiError) as caught:
      await exchange_access_token(CREDS)
    assert is_revoked_credentials_error(caught.value)
    assert caught.value.code == "invalid_client"

  async def test_does_not_classify_sustained_throttling_as_revoked(self, http: ShopifyHttp) -> None:
    # Classifying it as revoked would delete the stored credentials and force the merchant to reconnect over a rate limit.
    http.always = json_response({}, 429)
    with pytest.raises(ShopifyApiError) as caught:
      await exchange_access_token(CREDS)
    assert caught.value.status == 429
    assert not is_revoked_credentials_error(caught.value)
    assert len(http.calls) == 3
    assert http.waits == [1_000, 3_000]

  @pytest.mark.parametrize("shop_domain", ["minbutik.se", "10.0.0.5", "https://evil.example.com/x.myshopify.com", ""])
  async def test_refuses_a_stored_domain_that_is_not_a_myshopify_host_before_any_fetch(self, http: ShopifyHttp, shop_domain: str) -> None:
    with pytest.raises(ShopifyApiError) as caught:
      await exchange_access_token(ShopifyCredentials(shop_domain, "client-id", "client-secret"))
    assert (caught.value.code, caught.value.status) == (INVALID_SHOP_DOMAIN_CODE, 0)
    # Not a credentials problem: the row is malformed, not revoked upstream.
    assert not is_revoked_credentials_error(caught.value)
    assert http.calls == []

  async def test_refuses_a_host_that_resolves_to_a_private_address_without_retrying(self, http: ShopifyHttp) -> None:
    http.verdict = WebhookUrlValidationError(
      reason="private_address", detail="Resolved address 10.1.2.3 for minbutik.myshopify.com is not publicly routable (private_address)."
    )
    with pytest.raises(ShopifyApiError) as caught:
      await exchange_access_token(CREDS)
    assert caught.value.code == UNSAFE_SHOP_URL_CODE
    assert http.calls == []
    assert len(http.validated) == 1

  async def test_a_network_failure_is_retried_and_then_reported_as_status_0(self, http: ShopifyHttp) -> None:
    http.queue(httpx.ConnectError("boom"), json_response({"access_token": "token-2"}))
    assert await exchange_access_token(CREDS) == "token-2"
    http.queue(*(httpx.ConnectError("boom") for _ in range(3)))
    with pytest.raises(ShopifyApiError, match="Shopify token exchange failed: boom") as caught:
      await exchange_access_token(CREDS)
    assert caught.value.status == 0


@pytest.mark.asyncio
class TestShopifyGraphql:
  async def test_sends_the_token_header_against_the_pinned_version_and_returns_data(self, http: ShopifyHttp) -> None:
    http.queue(json_response({"data": {"shop": {"name": "Butiken"}}}))
    assert (await shopify_graphql(SESSION, "query { shop { name } }"))["shop"]["name"] == "Butiken"
    url, init = http.calls[0]
    assert url == f"https://minbutik.myshopify.com/admin/api/{SHOPIFY_API_VERSION}/graphql.json"
    assert init["headers"]["X-Shopify-Access-Token"] == "token-1"
    assert init["redirect"] == "manual"

  async def test_retries_a_throttled_response_before_surfacing_data(self, http: ShopifyHttp) -> None:
    http.queue(json_response({"errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}]}), json_response({"data": {"ok": True}}))
    assert await shopify_graphql(SESSION, "query { ok }") == {"ok": True}
    assert len(http.calls) == 2

  async def test_classifies_access_denied_as_revoked(self, http: ShopifyHttp) -> None:
    http.queue(denied())
    with pytest.raises(ShopifyApiError) as caught:
      await shopify_graphql(SESSION, "query { orders }")
    assert is_revoked_credentials_error(caught.value)

  async def test_classifies_http_401_as_revoked_without_retrying(self, http: ShopifyHttp) -> None:
    http.queue(json_response({}, 401))
    with pytest.raises(ShopifyApiError) as caught:
      await shopify_graphql(SESSION, "query { ok }")
    assert is_revoked_credentials_error(caught.value)
    assert len(http.calls) == 1

  async def test_treats_a_redirect_as_a_failure_not_a_hop_and_does_not_retry_it(self, http: ShopifyHttp) -> None:
    http.queue(httpx.Response(307, headers={"Location": "http://10.0.0.1/"}))
    with pytest.raises(ShopifyApiError) as caught:
      await shopify_graphql(SESSION, "query { ok }")
    assert caught.value.code == UNSAFE_SHOP_URL_CODE
    assert not is_revoked_credentials_error(caught.value)
    assert len(http.calls) == 1

  async def test_refuses_a_session_whose_domain_is_not_a_myshopify_host_before_any_fetch(self, http: ShopifyHttp) -> None:
    with pytest.raises(ShopifyApiError) as caught:
      await shopify_graphql(ShopifySession("internal.example", "token-1"), "query { ok }")
    assert caught.value.code == INVALID_SHOP_DOMAIN_CODE
    assert http.calls == []


def orders_data(*nodes: Any) -> dict[str, Any]:
  return {"orders": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": list(nodes)}}


@pytest.mark.asyncio
class TestListOrdersPage:
  async def test_passes_the_window_filter_and_cursor_and_unwraps_the_connection(self, http: ShopifyHttp) -> None:
    http.queue(
      json_response(
        {"data": {"orders": {"pageInfo": {"hasNextPage": True, "endCursor": "cursor-2"}, "nodes": [{"legacyResourceId": "1042", "name": "#1042"}]}}}
      )
    )
    page = await list_orders_page(SESSION, updated_at_min=WINDOW, after="cursor-1")
    assert (page.has_next_page, page.end_cursor, len(page.orders), page.addresses_withheld) == (True, "cursor-2", 1, False)
    assert http.body()["variables"] == {"first": SHOPIFY_PAGE_SIZE, "after": "cursor-1", "query": "updated_at:>='2026-05-01T00:00:00.000Z'"}

  async def test_asks_for_the_country_codes_only_nothing_else_from_the_addresses(self, http: ShopifyHttp) -> None:
    http.queue(
      json_response({"data": orders_data({"legacyResourceId": "1042", "shippingAddress": {"countryCodeV2": "NO"}, "billingAddress": {"countryCodeV2": "SE"}})})
    )
    order: Any = (await list_orders_page(SESSION, updated_at_min=WINDOW, after=None)).orders[0]
    assert order["shippingAddress"] == {"countryCodeV2": "NO"}
    assert order["billingAddress"] == {"countryCodeV2": "SE"}
    query = http.query()
    assert "shippingAddress { countryCodeV2 }" in query
    assert "billingAddress { countryCodeV2 }" in query
    # Each line's physical-product flag decides whether billing may stand in (#98).
    assert re.search(r"lineItems\([^)]*\) \{[\s\S]*requiresShipping", query)
    assert not re.search(r"address1|address2|zip|city|province|email|phone|customer|firstName|lastName", query)

  async def test_asks_whether_the_store_cancelled_the_order_with_and_without_the_addresses(self, http: ShopifyHttp) -> None:
    http.queue(
      json_response({"data": orders_data({"legacyResourceId": "1042", "cancelledAt": "2026-08-02T08:00:00Z"})}),
      json_response({"data": orders_data({"legacyResourceId": "1043", "cancelledAt": None})}),
    )
    page = await list_orders_page(SESSION, updated_at_min=WINDOW, after=None)
    assert page.orders[0]["cancelledAt"] == "2026-08-02T08:00:00Z"
    await list_orders_page(SESSION, updated_at_min=WINDOW, after=None, include_addresses=False)
    assert all(re.search(r"\bcancelledAt\b", http.query(call)) for call in (0, 1))

  async def test_tolerates_the_documented_protected_data_refusal(self, http: ShopifyHttp) -> None:
    # Shopify's documented shape for a field the app may not read: HTTP 200, the field null in data, an errors entry whose
    # path points at it.
    message = "This app is not approved to access the MailingAddress object. See https://partners.shopify.com/1/apps/2/customer_data for more details."
    http.queue(
      json_response(
        {
          "data": orders_data(*({"legacyResourceId": i, "shippingAddress": None, "billingAddress": None} for i in ("1042", "1043"))),
          "errors": [
            {"message": message, "path": ["orders", "nodes", 0, "shippingAddress"], "extensions": {"code": "ACCESS_DENIED"}},
            {
              "message": "This app is not approved to use the countryCodeV2 field.",
              "path": ["orders", "nodes", 1, "shippingAddress", "countryCodeV2"],
            },
            {"message": message, "path": ["orders", "nodes", 0, "billingAddress"], "extensions": {"code": "ACCESS_DENIED"}},
          ],
        }
      )
    )
    page = await list_orders_page(SESSION, updated_at_min=WINDOW, after=None)
    assert len(page.orders) == 2
    assert page.addresses_withheld is True
    # Answered in place: no retry, and nothing classified as revoked.
    assert len(http.calls) == 1

  async def test_tolerates_a_withheld_billing_address_on_its_own(self, http: ShopifyHttp) -> None:
    http.queue(
      json_response(
        {
          "data": orders_data({"legacyResourceId": "2001", "shippingAddress": None, "billingAddress": None}),
          "errors": [
            {
              "message": "This app is not approved to access the MailingAddress object.",
              "path": ["orders", "nodes", 0, "billingAddress"],
              "extensions": {"code": "ACCESS_DENIED"},
            }
          ],
        }
      )
    )
    page = await list_orders_page(SESSION, updated_at_min=WINDOW, after=None)
    assert (len(page.orders), page.addresses_withheld, len(http.calls)) == (1, True, 1)

  async def test_retries_once_without_the_addresses_when_the_whole_query_is_refused(self, http: ShopifyHttp) -> None:
    http.queue(denied(), json_response({"data": orders_data({"legacyResourceId": "1042"})}))
    page = await list_orders_page(SESSION, updated_at_min=WINDOW, after=None)
    assert (len(page.orders), page.addresses_withheld, len(http.calls)) == (1, True, 2)
    assert "shippingAddress" in http.query(0)
    assert "billingAddress" in http.query(0)
    # The retry asks for exactly the fields that worked before the addresses were added.
    assert not re.search(r"shippingAddress|billingAddress|requiresShipping", http.query(1))

  async def test_still_classifies_as_revoked_when_refused_without_the_addresses_too(self, http: ShopifyHttp) -> None:
    http.queue(denied(), denied())
    with pytest.raises(ShopifyApiError) as caught:
      await list_orders_page(SESSION, updated_at_min=WINDOW, after=None)
    assert is_revoked_credentials_error(caught.value)
    assert len(http.calls) == 2

  async def test_still_fails_on_an_error_outside_the_address_even_next_to_a_tolerated_one(self, http: ShopifyHttp) -> None:
    http.queue(
      json_response(
        {
          "data": orders_data({"legacyResourceId": "1042", "shippingAddress": None}),
          "errors": [
            {"message": "withheld", "path": ["orders", "nodes", 0, "shippingAddress"]},
            {"message": "Internal error", "path": ["orders", "nodes", 0, "taxLines"]},
          ],
        }
      )
    )
    with pytest.raises(ShopifyApiError, match="Internal error") as caught:
      await list_orders_page(SESSION, updated_at_min=WINDOW, after=None)
    assert not is_revoked_credentials_error(caught.value)

  async def test_leaves_the_addresses_out_when_the_caller_stopped_asking_for_them(self, http: ShopifyHttp) -> None:
    http.queue(json_response({"data": orders_data()}))
    page = await list_orders_page(SESSION, updated_at_min=WINDOW, after=None, include_addresses=False)
    assert not re.search(r"shippingAddress|billingAddress|requiresShipping", http.query())
    assert page.addresses_withheld is False


@pytest.mark.asyncio
class TestConnectionProbe:
  @staticmethod
  def token() -> httpx.Response:
    return json_response({"access_token": "token-1", "scope": "read_orders", "expires_in": 86399})

  @staticmethod
  def orders_denied() -> httpx.Response:
    """Shopify's answer to the probe on a token without read_orders (PH 161)."""
    return denied("Access denied for orders field.")

  @staticmethod
  def granted(*handles: str) -> httpx.Response:
    return json_response({"data": {"currentAppInstallation": {"accessScopes": [{"handle": h} for h in handles]}}})

  @staticmethod
  async def connect_error() -> ShopifyConnectError:
    with pytest.raises(ShopifyConnectError) as caught:
      await api_client.test_connection_and_fetch_shop_info(CREDS)
    return caught.value

  async def test_returns_the_shop_info_and_asks_nothing_more_on_a_working_store(self, http: ShopifyHttp) -> None:
    http.queue(self.token(), json_response({"data": {"shop": {"name": "Butiken", "currencyCode": "sek"}, "orders": {"nodes": []}}}))
    assert await api_client.test_connection_and_fetch_shop_info(CREDS) == ShopifyShopInfo(name="Butiken", currency="SEK")
    assert len(http.calls) == 2
    assert "query ConnectProbe" in http.query(1)

  async def test_names_read_orders_as_not_granted_when_the_store_never_approved_it(self, http: ShopifyHttp) -> None:
    http.queue(self.token(), self.orders_denied(), self.granted("read_products"))
    error = await self.connect_error()
    assert error.kind == "orders_scope_not_granted"
    assert error.granted_scopes == ["read_products"]
    # The granted set is read from the installation, not from the token response's scope field (a readback of the version's
    # declared scopes).
    assert "currentAppInstallation" in http.query(2)
    assert isinstance(error.underlying, ShopifyApiError)
    assert "Access denied for orders field." in error.message

  async def test_reports_an_installation_with_no_granted_scopes_as_not_granted(self, http: ShopifyHttp) -> None:
    http.queue(self.token(), self.orders_denied(), self.granted())
    error = await self.connect_error()
    assert (error.kind, error.granted_scopes) == ("orders_scope_not_granted", [])

  @pytest.mark.parametrize("scope", ["read_orders", "write_orders"])
  async def test_blames_protected_customer_data_when_orders_are_granted_yet_refused(self, http: ShopifyHttp, scope: str) -> None:
    http.queue(self.token(), self.orders_denied(), self.granted("read_products", scope))
    assert (await self.connect_error()).kind == "orders_protected_data"

  async def test_stays_honest_when_the_granted_scopes_cannot_be_read_either(self, http: ShopifyHttp) -> None:
    http.queue(self.token(), self.orders_denied(), denied())
    error = await self.connect_error()
    assert (error.kind, error.granted_scopes) == ("orders_access_denied", None)

  async def test_says_the_app_is_not_installed_when_the_token_exchange_says_so(self, http: ShopifyHttp) -> None:
    http.queue(json_response({"error": "invalid_request", "error_description": "The application is not installed on this shop."}, 400))
    assert (await self.connect_error()).kind == "app_not_installed"
    assert len(http.calls) == 1

  async def test_says_the_app_and_store_are_in_different_organizations_on_shop_not_permitted(self, http: ShopifyHttp) -> None:
    http.queue(json_response({"error": "shop_not_permitted", "error_description": "Client credentials cannot be performed on this shop."}, 400))
    assert (await self.connect_error()).kind == "other_organization"

  async def test_says_the_credentials_were_rejected_on_invalid_client(self, http: ShopifyHttp) -> None:
    http.queue(json_response({"error": "invalid_client"}, 400))
    assert (await self.connect_error()).kind == "credentials_rejected"

  async def test_reports_a_shopify_side_failure_as_unreachable(self, http: ShopifyHttp) -> None:
    http.queue(self.token(), json_response({}, 500))
    assert (await self.connect_error()).kind == "unreachable"

  async def test_fetch_granted_scopes_lists_the_handles_and_never_raises(self, http: ShopifyHttp) -> None:
    http.queue(json_response({"data": {"currentAppInstallation": {"accessScopes": [{"handle": "read_orders"}, None, {"handle": ""}]}}}))
    assert await fetch_granted_scopes(SESSION) == ["read_orders"]
    http.queue(json_response({"data": {"currentAppInstallation": None}}))
    assert await fetch_granted_scopes(SESSION) is None
    http.queue(json_response({}, 401))
    assert await fetch_granted_scopes(SESSION) is None


ALL_WITHHELD = ShopifyOrderContact(name=None, company=None, email=None, withheld=["name", "company", "email"])


@pytest.mark.asyncio
class TestFetchOrderContact:
  async def test_reads_one_order_by_its_global_id_and_asks_for_nothing_but_the_billing_contact(self, http: ShopifyHttp) -> None:
    address = {"name": "Anna Andersson", "firstName": "Anna", "lastName": "Andersson", "company": "Kund AB"}
    http.queue(json_response({"data": {"order": {"email": " kund@example.se ", "billingAddress": address}}}))
    contact = await fetch_order_contact(SESSION, "1001")
    assert contact == ShopifyOrderContact(name="Anna Andersson", company="Kund AB", email="kund@example.se", withheld=[])
    assert http.body()["variables"] == {"id": "gid://shopify/Order/1001"}
    assert "billingAddress { name firstName lastName company }" in http.query()
    # No street, phone or shipping address: only what the invoice customer needs.
    assert not re.search(r"address1|phone|shippingAddress|customer \{", http.query())

  async def test_joins_first_and_last_name_when_the_address_has_no_full_name(self, http: ShopifyHttp) -> None:
    address = {"name": None, "firstName": "Anna", "lastName": "Andersson", "company": "  "}
    http.queue(json_response({"data": {"order": {"email": None, "billingAddress": address}}}))
    assert await fetch_order_contact(SESSION, "1001") == ShopifyOrderContact(name="Anna Andersson", company=None, email=None, withheld=[])

  async def test_reports_the_fields_a_store_withholds_instead_of_failing(self, http: ShopifyHttp) -> None:
    http.queue(
      json_response(
        {
          "data": {"order": {"email": None, "billingAddress": None}},
          "errors": [
            {"message": "This app is not approved to access the email field.", "path": ["order", "email"]},
            {"message": "This app is not approved to access addresses.", "path": ["order", "billingAddress"]},
          ],
        }
      )
    )
    assert await fetch_order_contact(SESSION, "1001") == ALL_WITHHELD

  async def test_maps_a_withheld_name_inside_the_address_to_name_only(self, http: ShopifyHttp) -> None:
    address = {"name": None, "firstName": None, "lastName": None, "company": "Kund AB"}
    http.queue(
      json_response(
        {
          "data": {"order": {"email": "kund@example.se", "billingAddress": address}},
          "errors": [{"message": "redacted", "path": ["order", "billingAddress", field]} for field in ("name", "firstName")],
        }
      )
    )
    contact = await fetch_order_contact(SESSION, "1001")
    assert contact == ShopifyOrderContact(name=None, company="Kund AB", email="kund@example.se", withheld=["name"])

  async def test_treats_a_refused_query_as_everything_withheld_not_as_revoked(self, http: ShopifyHttp) -> None:
    http.queue(json_response({"errors": [{"message": "Access denied", "path": ["order"], "extensions": {"code": "ACCESS_DENIED"}}]}))
    assert await fetch_order_contact(SESSION, "1001") == ALL_WITHHELD

  async def test_returns_none_when_the_store_has_no_such_order(self, http: ShopifyHttp) -> None:
    http.queue(json_response({"data": {"order": None}}))
    assert await fetch_order_contact(SESSION, "1001") is None

  async def test_still_raises_other_api_failures(self, http: ShopifyHttp) -> None:
    http.queue(json_response({"errors": "Unauthorized"}, 401))
    with pytest.raises(ShopifyApiError):
      await fetch_order_contact(SESSION, "1001")


SHOP = "minbutik.myshopify.com"
ORDERS_REFUSED = ShopifyApiError("Shopify GraphQL error: Access denied for orders field.", 403, "ACCESS_DENIED")


class TestConnectFailure:
  def test_tells_a_store_that_never_approved_read_orders_to_approve_it_there_and_lists_what_it_has(self) -> None:
    message = connect_failure_message(ShopifyConnectError("orders_scope_not_granted", ORDERS_REFUSED, ["read_products", "read_customers"]), SHOP)
    for part in (
      "har inte godkänt behörigheten read_orders",
      "Godkänt på butiken nu: read_products, read_customers.",
      "ny appversion",
      "avinstallera appen och installera den igen",
      SHOP,
    ):
      assert part in message

  def test_says_so_when_the_store_granted_nothing(self) -> None:
    message = connect_failure_message(ShopifyConnectError("orders_scope_not_granted", ORDERS_REFUSED, []), SHOP)
    assert "Butiken har inte godkänt någon behörighet för appen." in message

  def test_names_protected_customer_data_when_read_orders_is_granted_yet_refused(self) -> None:
    message = connect_failure_message(ShopifyConnectError("orders_protected_data", ORDERS_REFUSED, ["read_orders"]), SHOP)
    assert "Protected customer data access" in message
    assert "har inte godkänt behörigheten read_orders" not in message

  @pytest.mark.parametrize(
    ("kind", "sentence"),
    [
      ("app_not_installed", "Appen är inte installerad i butiken"),
      ("other_organization", "olika organisationer"),
      ("credentials_rejected", "godtog inte klient-ID och klienthemlighet"),
      ("orders_access_denied", "read_orders"),
      ("unreachable", "Kunde inte nå butiken"),
    ],
  )
  def test_gives_one_actionable_sentence_per_token_exchange_cause(self, kind: ShopifyConnectFailureKind, sentence: str) -> None:
    assert sentence in connect_failure_message(ShopifyConnectError(kind, ShopifyApiError("Shopify token exchange 400", 401)), SHOP)

  def test_keeps_the_old_generic_sentence_for_anything_that_is_not_a_classified_connect_failure(self) -> None:
    assert "Kontrollera adressen" in connect_failure_message(Exception("boom"), SHOP)

  def test_never_uses_an_em_or_en_dash(self) -> None:
    kinds = get_args(ShopifyConnectFailureKind.__value__)
    assert len(kinds) == 7
    for kind in kinds:
      assert not re.search("[\u2013\u2014]", connect_failure_message(ShopifyConnectError(kind, ORDERS_REFUSED, ["read_products"]), SHOP))

  def test_status_is_502_only_when_shopify_could_not_be_reached(self) -> None:
    assert connect_failure_status(ShopifyConnectError("unreachable", Exception("x"))) == 502
    assert connect_failure_status(ShopifyConnectError("orders_scope_not_granted", ORDERS_REFUSED, [])) == 400
    assert connect_failure_status(Exception("x")) == 400
