"""Payments the collections provider took in, booked on the invoice (src/lib/collections/collected-payments.ts,
invoicing.api.17).

Stub (PLAN 4.10), needed by the collected-payment routes (invoicing.api.15). Answers and rows are mappings with the TypeScript's keys.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def book_collected_payment(session: AsyncSession, company_id: Any, payment_id: str, *, user_id: Any, log: Any = None) -> dict[str, Any]:
  """bookCollectedPayment: `{ok: True, journalEntryId, invoicePaymentId, writeOffId, alreadyBooked}`, or `{ok: False,
  outcome}` with outcome 'needs_review' (plus `reason`), 'not_found', 'ignored' or 'busy'."""
  raise PortStub("src/lib/collections/collected-payments.ts:bookCollectedPayment")
