"""The items that came in the same delivery as an inbox item (src/lib/inkorg/pairs-read.ts, documents.api.07)."""

from typing import Any, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


class DeliverySiblings(TypedDict):
  items: list[dict[str, Any]]
  # The arrivals each item was read through, by item id, for pair_inbox_items.
  arrival_ids: dict[str, list[str]]


async def read_delivery_siblings(session: AsyncSession, company_id: Any, item: dict[str, Any]) -> DeliverySiblings:
  """readDeliverySiblings: the items that came in the same delivery as `item`, the item itself included (the other
  outputs of its arrivals, the other attachments of its inbound mail and of its hunted message). Stub (PLAN 4.10):
  documents.api.07 ports pairs-read.ts; needed by documents.api.04 (bank-match/refresh.ts readPaymentCard)."""
  raise PortStub("src/lib/inkorg/pairs-read.ts:readDeliverySiblings")
