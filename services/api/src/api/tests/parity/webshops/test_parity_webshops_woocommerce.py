"""Parity of the WooCommerce store address and order currency with Accounted (recorded by
docs/port/tools/parity/record_webshops_woocommerce.py): 19,540 typed addresses, and every currency symbol a plugin may write
against every store currency Intl knows."""

from typing import Any

from api.woocommerce.api_client import normalize_store_url
from api.woocommerce.order_currency import decode_currency_entities, is_known_currency_code, resolve_order_currency


def order_currency(raw: str, store_currency: str | None) -> dict[str, Any]:
  return {"decoded": decode_currency_entities(raw), "known": is_known_currency_code(raw), "resolved": resolve_order_currency(raw, store_currency)}


def test_store_url_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(normalize_store_url, parity_fixture("webshops/wooStoreUrl.expected.json.gz"))


def test_order_currency_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(order_currency, parity_fixture("webshops/wooOrderCurrency.expected.json.gz"))
