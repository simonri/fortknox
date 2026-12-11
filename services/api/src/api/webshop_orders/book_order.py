"""The webbshop order booking door the order routes run (src/lib/webshop-orders/book-order.ts).

Stub (PLAN 4.10): webshops.api.05 ports the file. Needed by platform.tests.10
(tests/integrity/test_pg_posting_parity_blocks.py, the webbshop flows).
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def assert_order_bookable(session: AsyncSession, company_id: Any, order: dict[str, Any]) -> dict[str, Any] | None:
  """assertOrderBookable: None when the order may be booked, else the OrderBookableFailure."""
  raise PortStub("src/lib/webshop-orders/book-order.ts:assertOrderBookable")


async def resolve_order_fx(session: AsyncSession, company_id: Any, order: dict[str, Any]) -> dict[str, Any] | None:
  """resolveOrderFx: the order with its SEK total resolved, or None when no rate could be found."""
  raise PortStub("src/lib/webshop-orders/book-order.ts:resolveOrderFx")


async def book_order_through_engine(session: AsyncSession, company_id: Any, user_id: Any, order: dict[str, Any], input_: dict[str, Any]) -> dict[str, Any]:
  """bookOrderThroughEngine: `{ok: True, journal_entry_id, ...}` or `{ok: False, kind, ...}`."""
  raise PortStub("src/lib/webshop-orders/book-order.ts:bookOrderThroughEngine")
