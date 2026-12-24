"""The release step of the collections rebook: the collections_rebook_release RPC (migration
20261021120200_collections_rebook.sql; db_objects: platform, python_service; called by src/lib/collections/rebook.ts).

Stub (PLAN 4.10), needed by platform.tests.06 (tests/integrity/test_pg_collections_rebook.py); invoicing.api.19 ports
it with rebook.ts.
"""

from typing import Any, TypedDict
from uuid import UUID

from api.common.port_stub import PortStub


class RebookRelease(TypedDict):
  reversed_entry_id: UUID
  storno_entry_id: UUID
  invoice_id: UUID


async def collections_rebook_release(session: Any, company_id: UUID, collected_payment_id: UUID) -> RebookRelease:
  """Take a booked collected payment whose C voucher a posted storno reversed off the books: delete its collections
  invoice_payments row inside the one gnubok.collections_rebook window (set through sanctioned(), closed again before
  returning) and put the collected payment back to pending, appending the reversed voucher to rebooked_entry_ids.
  Refuses, with the SQL's code first in the message, COLLECTIONS_REBOOK_NOT_FOUND (not in this company),
  COLLECTIONS_REBOOK_NOT_BOOKED, COLLECTIONS_REBOOK_SETTLED (a payout cleared it), COLLECTIONS_REBOOK_NOT_REVERSED
  (no posted storno reversed the voucher) and COLLECTIONS_REBOOK_PAYMENT_MISMATCH (the payment row is not the
  collections row on the voucher). Service-role only: never reachable by a signed-in member."""
  raise PortStub("supabase/migrations/20261021120200_collections_rebook.sql:collections_rebook_release")


async def rebook_collected_payment(session: Any, company_id: Any, payment_id: str, *, user_id: Any, log: Any = None) -> dict[str, Any]:
  """rebookCollectedPayment: `{ok: True, reversedEntryId, stornoEntryId, booking}` (book_collected_payment's answer), or
  `{ok: False, outcome}` with outcome 'not_found', 'not_booked', 'settled', 'busy' or 'voucher_not_posted'."""
  raise PortStub("src/lib/collections/rebook.ts:rebookCollectedPayment")
