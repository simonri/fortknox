"""Minimal Shopify GraphQL Admin API client for the order feed (port of src/extensions/general/shopify/lib/api-client.ts).

The shop domain is tenant input the server connects to, so every request re-normalises the stored domain to
`<handle>.myshopify.com` and goes through `safe_fetch`: public addresses only, checked at request time, and no redirects
followed.

Auth is the client credentials grant: the merchant creates a custom app in their own Shopify Dev Dashboard (the
admin-created custom apps with revealable shpat_ tokens were discontinued 2026-01-01) and pastes the app's client
id/secret; the server exchanges those for a ~24h access token at the start of every run. REST is legacy since 2024, so
everything here is GraphQL against a pinned API version.

Rate limiting is cost-based (points/second leaky bucket); a throttled query comes back as HTTP 200 with a THROTTLED GraphQL
error, so both that and plain 429/5xx get a short backoff before the error is surfaced.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from api.common import utils
from api.common.abort import AbortSignal
from api.common.js_error import error_message
from api.common.js_json import js_stringify, json_parse
from api.common.safe_fetch import is_unsafe_url_error, safe_fetch
from api.common.zod import js_trim
from api.shopify.credentials import ShopifyCredentials
from api.shopify.types import ShopifyOrder, ShopifyShopInfo

SHOPIFY_API_VERSION = "2026-07"
"""Pinned Admin API version; bump quarterly (supported >= 12 months)."""
SHOPIFY_PAGE_SIZE = 24
"""Orders per page. The API caps `first` at 250, but query cost is what binds here: each order carries nested
lineItems/shippingLines connections, and a single GraphQL query must stay under the 1000-point ceiling. The requested cost
is linear in this number (2 + pageSize * per-order cost), and the per-order cost is at least 36 (the order, lineItems 2 +
25, shippingLines 2 + 5, shippingAddress 1), so a 25-order page cost at least 902. Each address is one object with one enum
(1 point per order; requiresShipping is a scalar, 0): 24 orders with billingAddress added (#98) never cost more than the 25
without it did, since 24 * (c + 1) <= 25 * c for any per-order cost c >= 24."""
SHOPIFY_LINE_ITEMS_PAGE = 25
"""Line items fetched per order; more than this drops the line snapshot."""
SHOPIFY_SHIPPING_LINES_PAGE = 5
"""Shipping lines fetched per order; >5 on one order is effectively unheard of."""

_REQUEST_TIMEOUT_MS = 30_000
_RETRYABLE_STATUS = frozenset({429, 502, 503, 504})
_RETRY_DELAYS_MS = (1_000, 3_000)

INVALID_SHOP_DOMAIN_CODE = "accounted_invalid_shop_domain"
"""Error code on a ShopifyApiError when the stored shop domain fails re-normalisation."""
UNSAFE_SHOP_URL_CODE = "accounted_unsafe_shop_url"
"""Error code on a ShopifyApiError when the SSRF guard refused to connect."""
_ACCESS_DENIED_CODE = "ACCESS_DENIED"
"""GraphQL error code Shopify uses for a missing scope or a protected-data refusal."""


@dataclass(frozen=True, slots=True)
class ShopifySession:
  """A run-scoped session: the exchanged token lives ~24h and is never stored."""

  shop_domain: str
  access_token: str


class ShopifyApiError(Exception):
  """`status` is the HTTP status, or 0 for network-level / GraphQL-level failures; `code` the GraphQL error code (e.g.
  ACCESS_DENIED) or OAuth error, if any."""

  def __init__(self, message: str, status: int, code: str | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.status = status
    self.code = code


def is_revoked_credentials_error(error: object) -> bool:
  """Whether an API error means the credentials themselves are dead (app deleted or secret rotated in the Dev Dashboard), as
  opposed to a transient failure. Used to flip a connection to status 'revoked' so the UI offers a reconnect instead of the
  cron retrying forever."""
  return isinstance(error, ShopifyApiError) and error.status in (401, 403)


_ADMIN_URL = re.compile(r"(?:https?://)?admin\.shopify\.com/store/([a-z0-9][a-z0-9-]*)(?:[/?#]|\Z)")
_SHOP_DOMAIN = re.compile(r"[a-z0-9][a-z0-9-]*\.myshopify\.com")


def normalize_shop_domain(value: str) -> str | None:
  """Normalize user input to a bare myshopify.com domain. Accepts the domain with or without scheme/path, the bare store
  handle, and a pasted admin URL (admin.shopify.com/store/<handle>). Anything that does not resolve to
  <handle>.myshopify.com returns None: the Admin API only lives there, and refusing arbitrary hosts doubles as the SSRF guard
  (the server never fetches a user-controlled hostname)."""
  value = js_trim(value).lower()
  if not value:
    return None
  admin_match = _ADMIN_URL.match(value)
  if admin_match:
    return f"{admin_match[1]}.myshopify.com"
  value = re.split(r"[/?#]", re.sub(r"\Ahttps?://", "", value))[0]
  if not value:
    return None
  if "." not in value:
    value = f"{value}.myshopify.com"
  return value if _SHOP_DOMAIN.fullmatch(value) else None


def _shop_origin_of(shop_domain: str) -> str:
  """Re-run the connect-time normalisation on the STORED shop domain at use time and return the https origin to call: the
  database value is not trusted to still be a myshopify.com host. Anything else is refused with a clear, non-retryable error
  instead of fetched."""
  normalized = normalize_shop_domain(shop_domain)
  if not normalized:
    raise ShopifyApiError(f"Shopify shop domain is not a myshopify.com domain ({shop_domain}); reconnect the store", 0, INVALID_SHOP_DOMAIN_CODE)
  return f"https://{normalized}"


async def _post_json(url: str, body: Any, headers: Mapping[str, str]) -> httpx.Response:
  """safe_fetch: public address only (checked now, not at connect time), no redirects. A 3xx from the host is a failure,
  never a hop."""
  return await safe_fetch(
    url,
    {
      "method": "POST",
      "headers": {"Content-Type": "application/json", "Accept": "application/json", **headers},
      "body": js_stringify(body),
      "signal": AbortSignal.timeout(_REQUEST_TIMEOUT_MS),
    },
  )


async def _json_object(response: httpx.Response) -> dict[str, Any]:
  """`(await response.json().catch(() => null))`, read through `?.`: anything but an object has none of the keys."""
  try:
    body = json_parse(await response.aread())
  except Exception:
    return {}
  return body if isinstance(body, dict) else {}


async def _post_with_retries(url: str, body: Any, headers: Mapping[str, str], attempt: int, label: str) -> httpx.Response | None:
  """One attempt. None after a transport failure that has been waited out and may be retried. A guard refusal (private
  address, redirect) is terminal: retrying the same URL cannot succeed and must not spend the backoff budget."""
  try:
    return await _post_json(url, body, headers)
  except Exception as error:
    if is_unsafe_url_error(error):
      raise ShopifyApiError(f"Shopify host refused by outbound URL guard: {getattr(error, 'detail', '')}", 0, UNSAFE_SHOP_URL_CODE) from error
    if attempt >= len(_RETRY_DELAYS_MS):
      raise ShopifyApiError(f"{label} failed: {error_message(error)}", 0) from error
  await utils.sleep(_RETRY_DELAYS_MS[attempt])
  return None


async def exchange_access_token(creds: ShopifyCredentials) -> str:
  """Exchange the custom app's client id/secret for an access token (client credentials grant; expires_in ~86400s). Any 4xx
  here means the credentials are unusable (invalid_client, app uninstalled, plan gate), so it is reported as status 401 and
  classified as revoked; 429/5xx retry on the normal backoff schedule."""
  url = f"{_shop_origin_of(creds.shop_domain)}/admin/oauth/access_token"
  grant = {"client_id": creds.client_id, "client_secret": creds.client_secret, "grant_type": "client_credentials"}
  for attempt in range(len(_RETRY_DELAYS_MS) + 1):
    response = await _post_with_retries(url, grant, {}, attempt, "Shopify token exchange")
    if response is None:
      continue

    if response.is_success:
      token = (await _json_object(response)).get("access_token")
      if isinstance(token, str) and token:
        return token
      raise ShopifyApiError("Shopify token exchange returned no access token", 0)

    status = response.status_code
    if status in _RETRYABLE_STATUS and attempt < len(_RETRY_DELAYS_MS):
      await response.aclose()
      await utils.sleep(_RETRY_DELAYS_MS[attempt])
      continue

    error_body = await _json_object(response)
    # Only a non-retryable 4xx means the credentials are unusable. A 429 that survived every retry is still throttling, not
    # revocation: mapping it to 401 would classify as revoked and delete the stored credentials.
    credential_failure = 400 <= status < 500 and status not in _RETRYABLE_STATUS
    description = error_body.get("error_description")
    raise ShopifyApiError(
      f"Shopify token exchange {status}{f': {description}' if description else ''}",
      401 if credential_failure else status,
      error_body.get("error"),
    )
  raise AssertionError("unreachable: the last attempt returns or raises")


async def create_shopify_session(creds: ShopifyCredentials) -> ShopifySession:
  """Exchange the credentials for a run-scoped session."""
  return ShopifySession(shop_domain=creds.shop_domain, access_token=await exchange_access_token(creds))


type GraphQLError = Mapping[str, Any]
"""`message`, `extensions.code`, and `path`: the response path of a field-level error, e.g. ['orders', 'nodes', 0,
'shippingAddress']."""


def _error_code(error: GraphQLError) -> str | None:
  return (error.get("extensions") or {}).get("code")


def _is_optional_field_error(error: GraphQLError, optional_fields: Sequence[str]) -> bool:
  """Whether a GraphQL error is scoped to (or below) one of the optional fields."""
  path = error.get("path")
  return isinstance(path, list) and any(isinstance(segment, str) and segment in optional_fields for segment in path)


async def shopify_graphql(session: ShopifySession, query: str, variables: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """POST one GraphQL query and answer its `data`. Retries THROTTLED (HTTP 200 + GraphQL error code), 429/5xx and network
  errors with a short backoff; 401/403 (token expired mid-run, app revoked) and ACCESS_DENIED (scope missing) raise a
  ShopifyApiError that classifies as revoked."""
  data, _ = await _request_graphql(session, query, variables or {}, ())
  return data


async def _request_graphql(
  session: ShopifySession, query: str, variables: Mapping[str, Any], optional_fields: Sequence[str]
) -> tuple[dict[str, Any], list[GraphQLError]]:
  """shopify_graphql, except that errors scoped to one of `optional_fields` are returned instead of raised, provided data
  came back. Shopify answers a field the app may not read (protected customer data) with HTTP 200, null in that field and an
  `errors` entry whose path points at it; for a field the caller can do without, that is a degraded answer, not a failed one.
  Errors anywhere else still raise exactly as in shopify_graphql."""
  url = f"{_shop_origin_of(session.shop_domain)}/admin/api/{SHOPIFY_API_VERSION}/graphql.json"
  headers = {"X-Shopify-Access-Token": session.access_token}
  for attempt in range(len(_RETRY_DELAYS_MS) + 1):
    may_retry = attempt < len(_RETRY_DELAYS_MS)
    response = await _post_with_retries(url, {"query": query, "variables": variables}, headers, attempt, "Shopify request")
    if response is None:
      continue

    if not response.is_success:
      await response.aclose()
      if response.status_code in _RETRYABLE_STATUS and may_retry:
        await utils.sleep(_RETRY_DELAYS_MS[attempt])
        continue
      raise ShopifyApiError(f"Shopify API {response.status_code}", response.status_code)

    body = await _json_object(response)
    data: dict[str, Any] | None = body.get("data")
    errors: list[GraphQLError] = body.get("errors") or []

    if errors:
      if may_retry and any(_error_code(e) == "THROTTLED" for e in errors):
        await utils.sleep(_RETRY_DELAYS_MS[attempt])
        continue
      fatal = [e for e in errors if not _is_optional_field_error(e, optional_fields)]
      if not fatal and data is not None:
        return data, errors
      # Only errors outside the optional fields decide the classification: a withheld optional field must never read as
      # revoked credentials.
      reported = fatal[0] if fatal else errors[0]
      message = reported.get("message")
      raise ShopifyApiError(
        f"Shopify GraphQL error: {'unknown GraphQL error' if message is None else message}",
        403 if any(_error_code(e) == _ACCESS_DENIED_CODE for e in fatal) else 0,
        _error_code(reported),
      )

    if data is None:
      raise ShopifyApiError("Shopify API returned no data", 0)
    return data, []
  raise AssertionError("unreachable: the last attempt returns or raises")


# Order fields for the feed. Customer/PII fields stay out (customer, email, names, street addresses): the order feed does
# not need them, and the verifikat reference is the order name/id. The one exception is the country code of the shipping and
# billing addresses and nothing else from them: the destination decides how a goods sale is taxed (domestic, EU distance sale
# under OSS, export; crm#1032), and for an order with nothing to ship (digital products, services) the customer's billing
# country is the evidence of where the customer is (#98). Each line's requiresShipping tells the two apart; it rides with the
# addresses, so the fallback query without them asks for exactly the fields that worked before either was added. Tax lines,
# line items and shipping lines carry the booking underlag (per-rate VAT, line snapshot). cancelledAt says the store
# cancelled the order; it needs no scope beyond read_orders, so both queries ask for it. Refunds come inline (plain list, not
# a connection), so no per-order follow-up requests are needed.
#
# Shopify counts addresses as protected customer data (the protected field "Address", level 2, covering billing and shipping
# alike). A store that withholds it from the app answers with the address null plus a field-scoped error; list_orders_page
# treats that as "no country", never as a failed page.
_ORDERS_QUERY_TEMPLATE = """
query OrdersFeed($first: Int!, $after: String, $query: String) {
  orders(first: $first, after: $after, query: $query, sortKey: UPDATED_AT) {
    pageInfo { hasNextPage endCursor }
    nodes {
      legacyResourceId
      name
      test
      createdAt
      processedAt
      updatedAt
      displayFinancialStatus
      cancelledAt
      paymentGatewayNames
      taxesIncluded
      totalPriceSet { shopMoney { amount currencyCode } }
      taxLines { ratePercentage priceSet { shopMoney { amount currencyCode } } }
      <SHIPPING_ADDRESS>
      <BILLING_ADDRESS>
      lineItems(first: <LINE_ITEMS_PAGE>) {
        pageInfo { hasNextPage }
        nodes {
          name
          quantity
          <REQUIRES_SHIPPING>
          discountedTotalSet { shopMoney { amount currencyCode } }
          taxLines { ratePercentage priceSet { shopMoney { amount currencyCode } } }
        }
      }
      shippingLines(first: <SHIPPING_LINES_PAGE>) {
        pageInfo { hasNextPage }
        nodes {
          title
          discountedPriceSet { shopMoney { amount currencyCode } }
          taxLines { ratePercentage priceSet { shopMoney { amount currencyCode } } }
        }
      }
      refunds {
        legacyResourceId
        createdAt
        totalRefundedSet { shopMoney { amount currencyCode } }
      }
    }
  }
}"""


def _build_orders_query(*, include_addresses: bool) -> str:
  return (
    _ORDERS_QUERY_TEMPLATE.replace("<SHIPPING_ADDRESS>", "shippingAddress { countryCodeV2 }" if include_addresses else "")
    .replace("<BILLING_ADDRESS>", "billingAddress { countryCodeV2 }" if include_addresses else "")
    .replace("<REQUIRES_SHIPPING>", "requiresShipping" if include_addresses else "")
    .replace("<LINE_ITEMS_PAGE>", str(SHOPIFY_LINE_ITEMS_PAGE))
    .replace("<SHIPPING_LINES_PAGE>", str(SHOPIFY_SHIPPING_LINES_PAGE))
  )


_ORDERS_QUERY = _build_orders_query(include_addresses=True)
_ORDERS_QUERY_WITHOUT_ADDRESSES = _build_orders_query(include_addresses=False)
_ADDRESS_FIELDS = ("shippingAddress", "billingAddress")
"""The address fields a store may withhold without failing the page."""


@dataclass(frozen=True, slots=True)
class OrdersPage:
  orders: list[ShopifyOrder]
  has_next_page: bool
  end_cursor: str | None
  addresses_withheld: bool
  """The store refused the addresses on this request (protected customer data not granted to the app), so no order on the
  page carries a country. The page is otherwise complete. False when the addresses were not asked for."""


def _to_orders_page(data: Mapping[str, Any], *, addresses_withheld: bool) -> OrdersPage:
  orders = data["orders"]
  return OrdersPage(
    orders=orders["nodes"],
    has_next_page=orders["pageInfo"]["hasNextPage"],
    end_cursor=orders["pageInfo"]["endCursor"],
    addresses_withheld=addresses_withheld,
  )


async def list_orders_page(session: ShopifySession, *, updated_at_min: str, after: str | None, include_addresses: bool = True) -> OrdersPage:
  """One page of orders updated on/after the window start (`updated_at_min`, ISO), oldest-updated first so the caller's
  cursor advances chronologically; `after` is the previous page's end_cursor, or None for page one. Relay cursor pagination
  is stable across same-second ties, so no offset fallback is needed (unlike the WooCommerce client). `include_addresses`
  asks for the shipping and billing countries: the sync stops asking for the rest of a run once the store refused them.

  A withheld address never fails the page. The documented answer (null field plus a field-scoped error) is tolerated in
  place. Should the store instead refuse the whole query with ACCESS_DENIED, the page is asked once more without the
  addresses: only if that also fails is read_orders itself missing, and the error propagates (classified as revoked) exactly
  as before the addresses were added. Without this, adding one optional field could flip a working connection to revoked and
  wipe its credentials."""
  variables = {"first": SHOPIFY_PAGE_SIZE, "after": after, "query": f"updated_at:>='{updated_at_min}'"}
  if not include_addresses:
    return _to_orders_page(await shopify_graphql(session, _ORDERS_QUERY_WITHOUT_ADDRESSES, variables), addresses_withheld=False)

  try:
    data, optional_field_errors = await _request_graphql(session, _ORDERS_QUERY, variables, _ADDRESS_FIELDS)
  except ShopifyApiError as error:
    if error.code != _ACCESS_DENIED_CODE:
      raise
    return _to_orders_page(await shopify_graphql(session, _ORDERS_QUERY_WITHOUT_ADDRESSES, variables), addresses_withheld=True)
  return _to_orders_page(data, addresses_withheld=bool(optional_field_errors))


_PROBE_QUERY = """
query ConnectProbe {
  shop { name currencyCode }
  orders(first: 1) { nodes { legacyResourceId } }
}"""

# The scopes the store has actually granted this installation. A version's declared scopes are not that: a scope added in a
# new app version only reaches an installed store once the change is approved on the store, and the client credentials token
# carries the granted set (PH 161).
_GRANTED_SCOPES_QUERY = """
query GrantedScopes {
  currentAppInstallation { accessScopes { handle } }
}"""

type ShopifyConnectFailureKind = Literal[
  "app_not_installed",
  "other_organization",
  "credentials_rejected",
  "orders_scope_not_granted",
  "orders_protected_data",
  "orders_access_denied",
  "unreachable",
]
"""Why connecting a store failed, as far as Shopify's answer tells. Each kind maps to one thing the merchant changes in
Shopify.

- app_not_installed: token exchange: the app exists but is not installed on this store.
- other_organization: token exchange: shop_not_permitted, the app and store are in different organizations.
- credentials_rejected: token exchange refused the client id/secret (or the address is not that store's).
- orders_scope_not_granted: the store has not granted read_orders to the installation (`granted_scopes` lists what it has).
- orders_protected_data: read_orders is granted, yet orders are refused: protected customer data access is missing.
- orders_access_denied: orders refused, and the granted scopes could not be read to tell the two causes apart.
- unreachable: network, 5xx, throttling or anything else: nothing for the merchant to change."""


class ShopifyConnectError(Exception):
  """`underlying` is the failure itself, kept for the log line; `granted_scopes` the scopes the store has granted the app,
  when the probe could read them."""

  def __init__(self, kind: ShopifyConnectFailureKind, underlying: Exception, granted_scopes: list[str] | None = None) -> None:
    message = error_message(underlying)
    super().__init__(message)
    self.message = message
    self.kind: ShopifyConnectFailureKind = kind
    self.underlying = underlying
    self.granted_scopes = granted_scopes


def _grants_order_read(scopes: Sequence[str]) -> bool:
  """A write scope includes its read scope."""
  return "read_orders" in scopes or "write_orders" in scopes


async def fetch_granted_scopes(session: ShopifySession) -> list[str] | None:
  """The granted scope handles, or None when they cannot be read. Never raises: it only enriches a connect error, and
  unreadable scopes leave out the scope hint."""
  try:
    data = await shopify_graphql(session, _GRANTED_SCOPES_QUERY)
    scopes = (data.get("currentAppInstallation") or {}).get("accessScopes")
    if not isinstance(scopes, list):
      return None
    handles = [(scope or {}).get("handle") for scope in scopes]
  except Exception:
    return None
  return [handle for handle in handles if isinstance(handle, str) and handle]


def _token_failure_kind(error: Exception) -> ShopifyConnectFailureKind:
  """Classify a failed token exchange (exchange_access_token's error)."""
  if not isinstance(error, ShopifyApiError):
    return "unreachable"
  message = error.message.lower()
  if "not installed" in message:
    return "app_not_installed"
  if error.code == "shop_not_permitted" or "shop_not_permitted" in message:
    return "other_organization"
  # exchange_access_token reports every non-retryable 4xx as 401.
  return "credentials_rejected" if error.status == 401 else "unreachable"


async def test_connection_and_fetch_shop_info(creds: ShopifyCredentials) -> ShopifyShopInfo:
  """Verify credentials and read shop metadata. The one-order probe inside the query is the authoritative check: it
  exercises the read_orders scope the feed needs, so an app without that scope fails here (ACCESS_DENIED) instead of at 03:15.

  Every failure is raised as a ShopifyConnectError naming its cause. On ACCESS_DENIED the granted scopes are read in a second
  request (failure path only, so a working store's connect is unchanged): read_orders missing from them means the store never
  approved it, typically a scope added in a later app version; read_orders present means the refusal is the protected
  customer data gate on orders."""
  try:
    session = await create_shopify_session(creds)
  except Exception as error:
    raise ShopifyConnectError(_token_failure_kind(error), error) from error

  try:
    data = await shopify_graphql(session, _PROBE_QUERY)
  except Exception as error:
    if isinstance(error, ShopifyApiError) and error.code == _ACCESS_DENIED_CODE:
      granted = await fetch_granted_scopes(session)
      kind: ShopifyConnectFailureKind = (
        "orders_access_denied" if granted is None else "orders_protected_data" if _grants_order_read(granted) else "orders_scope_not_granted"
      )
      raise ShopifyConnectError(kind, error, granted) from error
    raise ShopifyConnectError("credentials_rejected" if is_revoked_credentials_error(error) else "unreachable", error) from error
  shop = data.get("shop") or {}
  currency = shop.get("currencyCode")
  return ShopifyShopInfo(name=shop.get("name"), currency=currency.upper() if currency else None)


# One order's billing contact, read on demand when the user creates an invoice from that order (Skapa faktura), never by the
# feed. The sync keeps storing no names or emails (crm#1032); this reads them one order at a time and the caller keeps them
# only on the customer the user creates.
#
# Name, email and address are protected customer data (level 2 fields, which Shopify grants a merchant's own app by plan). A
# store that withholds one answers with null plus a field-scoped error, reported in `withheld` rather than failing; a store
# that refuses the whole query (ACCESS_DENIED) reports all three withheld. Neither ever reads as revoked credentials here.
_ORDER_CONTACT_QUERY = """
query OrderContact($id: ID!) {
  order(id: $id) {
    email
    billingAddress { name firstName lastName company }
  }
}"""

type ShopifyContactField = Literal["name", "company", "email"]
"""Fields the order contact lookup can report as withheld."""

_CONTACT_FIELDS: tuple[ShopifyContactField, ...] = ("name", "company", "email")


@dataclass(frozen=True, slots=True)
class ShopifyOrderContact:
  name: str | None
  company: str | None
  email: str | None
  withheld: list[ShopifyContactField]
  """Fields the store did not share with the app (protected customer data)."""


def _clean_contact_text(value: str | None) -> str | None:
  return js_trim(value) or None if value is not None else None


def _withheld_contact_fields(error: GraphQLError) -> tuple[ShopifyContactField, ...]:
  """The contact fields one field-scoped error covers."""
  path = [segment for segment in error.get("path") or [] if isinstance(segment, str)]
  if "email" in path:
    return ("email",)
  if "billingAddress" not in path:
    return ()
  if "company" in path:
    return ("company",)
  if any(segment in ("name", "firstName", "lastName") for segment in path):
    return ("name",)
  return ("name", "company")


async def fetch_order_contact(session: ShopifySession, order_id: str) -> ShopifyOrderContact | None:
  """The billing name, company and email of one order, by its numeric id (legacyResourceId). None when the store has no such
  order (deleted since the sync, or another store's id)."""
  try:
    data, field_errors = await _request_graphql(session, _ORDER_CONTACT_QUERY, {"id": f"gid://shopify/Order/{order_id}"}, ("email", "billingAddress"))
  except ShopifyApiError as error:
    if error.code == _ACCESS_DENIED_CODE:
      return ShopifyOrderContact(name=None, company=None, email=None, withheld=list(_CONTACT_FIELDS))
    raise

  order = data.get("order")
  if not order:
    return None
  withheld = {field for error in field_errors for field in _withheld_contact_fields(error)}
  address = order.get("billingAddress") or {}
  joined_name = " ".join(part for part in (_clean_contact_text(address.get("firstName")), _clean_contact_text(address.get("lastName"))) if part)
  return ShopifyOrderContact(
    name=_clean_contact_text(address.get("name")) or joined_name or None,
    company=_clean_contact_text(address.get("company")),
    email=_clean_contact_text(order.get("email")),
    withheld=[field for field in _CONTACT_FIELDS if field in withheld],
  )
