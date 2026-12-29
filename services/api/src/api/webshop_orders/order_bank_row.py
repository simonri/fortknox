"""The bank row a webshop order's booking links to in the same act (src/lib/webshop-orders/order-bank-row.ts, crm#1993).

Stub (PLAN 4.10): webshops.api.07 ports the file. Needed by book_order.book_webshop_order's `transaction_id`, which only
the operation registry's door gives (agent.api.23); the order routes never name a bank row.
"""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def check_order_bank_row(
  session: AsyncSession, company_id: UUID | str, order: Mapping[str, Any], lines: Sequence[Mapping[str, Any]], transaction_id: str
) -> dict[str, Any]:
  """checkOrderBankRow: `{ok: True, row}` or `{ok: False, code, details}`, before anything is posted."""
  raise PortStub("src/lib/webshop-orders/order-bank-row.ts:checkOrderBankRow")


async def link_order_bank_row(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, transaction_id: str, journal_entry_id: str) -> dict[str, Any]:
  """linkOrderBankRow: links the row to the posted verifikat; a failure is answered, never raised."""
  raise PortStub("src/lib/webshop-orders/order-bank-row.ts:linkOrderBankRow")
