"""Parity of the advisories an agent reads before booking a webshop order with Accounted (recorded by
docs/port/tools/parity/record_webshops_service.py): codes, order and texts in both languages for 2,000 orders."""

from api.webshop_orders import service


def test_order_warnings_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(service.webshop_order_warnings, parity_fixture("webshops/orderWarnings.expected.json.gz"))
