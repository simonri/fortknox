"""Parity of the Shopify order mapping with Accounted (recorded by docs/port/tools/parity/record_webshops_shopify.py): the
webshop_orders rows of 3,000 seeded orders and their refunds, with their VAT buckets, line snapshots, days and countries."""

from typing import Any

from api.shopify.order_sync import map_order_to_webshop_row, map_refund_to_webshop_row, order_amount_unparseable

CONNECTION = {"id": "conn-1", "shop_name": "Butiken"}
SHOP = "minbutik.myshopify.com"


def shopify_rows(order: Any) -> dict[str, Any]:
  return {
    "unparseable": order_amount_unparseable(order),
    "order": map_order_to_webshop_row(CONNECTION, SHOP, order),
    "refunds": [map_refund_to_webshop_row(CONNECTION, SHOP, order, refund) for refund in order["refunds"]],
  }


def test_shopify_rows_match_ts(parity_fixture, assert_parity) -> None:
  # A refund without tax carries -0 there, which JSON.stringify wrote as 0 on the way to PostgREST.
  assert_parity(shopify_rows, parity_fixture("webshops/shopifyRows.expected.json.gz"), signed_zero=False)
