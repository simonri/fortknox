"""Bank rows that may pay an invoice under collection (src/lib/collections/bank-sweep.ts, invoicing.api.16).

Stub (PLAN 4.10), needed by POST /invoices/{invoice_id}/collection/possible-payments (invoicing.api.15).
Answers and rows are mappings with the TypeScript's keys.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def dismiss_possible_payment(session: AsyncSession, *, company_id: Any, invoice_id: str, hit_id: str, user_id: Any) -> dict[str, Any]:
  """dismissPossiblePayment: the bank row pays something else; `{ok: True}`, or `{ok: False, code}` with code
  COLLECTION_POSSIBLE_PAYMENT_NOT_FOUND or COLLECTION_POSSIBLE_PAYMENT_NOT_ACTIONABLE."""
  raise PortStub("src/lib/collections/bank-sweep.ts:dismissPossiblePayment")
