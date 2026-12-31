"""Parity of the Zettle purchase mapping with Accounted (recorded by docs/port/tools/parity/record_webshops_zettle.py): the
webshop_orders rows of 4,000 seeded sales and refunds."""

from typing import Any

from api.zettle.order_sync import map_purchase_to_webshop_rows, purchase_timestamp_iso, unsupported_reason


def zettle_rows(purchase: Any) -> dict[str, Any]:
  return {
    "at": purchase_timestamp_iso(purchase),
    "unsupported": unsupported_reason(purchase),
    "rows": map_purchase_to_webshop_rows({"id": "conn-1", "organization_name": "Caféet"}, "org-1", purchase),
  }


def test_zettle_rows_match_ts(parity_fixture, assert_parity) -> None:
  # A refund's 0 % bucket carries -0 there, which JSON.stringify wrote as 0 on the way to PostgREST.
  assert_parity(zettle_rows, parity_fixture("webshops/zettleRows.expected.json.gz"), signed_zero=False)
