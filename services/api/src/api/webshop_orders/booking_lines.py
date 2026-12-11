"""The prefill lines and description of a webbshop order's verifikat (src/lib/webshop-orders/booking-lines.ts).

Stub (PLAN 4.10): webshops.api.05 ports the file. Needed by platform.tests.10
(tests/integrity/test_pg_posting_parity_blocks.py, the webbshop flows).
"""

from typing import Any

from api.common.port_stub import PortStub


def order_booking_description(order: dict[str, Any]) -> str:
  """orderBookingDescription."""
  raise PortStub("src/lib/webshop-orders/booking-lines.ts:orderBookingDescription")


def build_order_booking_lines(*, order: dict[str, Any]) -> list[dict[str, Any]]:
  """buildOrderBookingLines."""
  raise PortStub("src/lib/webshop-orders/booking-lines.ts:buildOrderBookingLines")
