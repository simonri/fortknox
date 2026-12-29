"""Parity of the WooCommerce store address, order currency and order mapping with Accounted (recorded by
docs/port/tools/parity/record_webshops_woocommerce.py): 19,540 typed addresses, every currency symbol a plugin may write against
every store currency Intl knows, and the webshop_orders rows of 3,000 seeded orders and their refunds."""

from typing import Any

from api.woocommerce.api_client import normalize_store_url
from api.woocommerce.order_currency import decode_currency_entities, is_known_currency_code, resolve_order_currency
from api.woocommerce.order_sync import map_order_to_webshop_row, map_refund_to_webshop_row, order_amount_unparseable, order_removes

CONNECTION = {"id": "conn-1", "store_name": "Butiken", "currency": "SEK"}
SCOPE = "shop.se/butik"


def order_currency(raw: str, store_currency: str | None) -> dict[str, Any]:
  return {"decoded": decode_currency_entities(raw), "known": is_known_currency_code(raw), "resolved": resolve_order_currency(raw, store_currency)}


def woo_rows(order: Any, refunds: list[Any]) -> dict[str, Any]:
  return {
    "unparseable": order_amount_unparseable(order),
    "removes": order_removes(order),
    "order": map_order_to_webshop_row(CONNECTION, SCOPE, order),
    "refunds": [map_refund_to_webshop_row(CONNECTION, SCOPE, order, refund) for refund in refunds],
  }


def test_store_url_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(normalize_store_url, parity_fixture("webshops/wooStoreUrl.expected.json.gz"))


def test_order_currency_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(order_currency, parity_fixture("webshops/wooOrderCurrency.expected.json.gz"))


def test_woo_rows_match_ts(parity_fixture, assert_parity) -> None:
  # A refund without tax carries -0 there, which JSON.stringify wrote as 0 on the way to PostgREST.
  assert_parity(woo_rows, parity_fixture("webshops/wooRows.expected.json.gz"), signed_zero=False)
