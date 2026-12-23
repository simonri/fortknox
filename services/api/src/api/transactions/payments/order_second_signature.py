"""Where the second signature of a bank payment is given (port of src/lib/payments/orders/second-signature.ts, ported
early by banking.api.10): a payment the bank holds for another signatory (awaiting_second_signer).

The bank says it with the status, and the provider adapter reads it: at SEB the first BankID leaves the payments waiting
within seconds, and the other signatory signs the same basket or payment through a new authorisation under their own
PSU-ID (start_second_signature in order_signing). Otherwise the signature is given in the bank's online bank.

The answer is kept on the order's record, written with the move to awaiting_second_signer, which happens once per order.
Every reader (the list, the signing's view, the link and its page, the start itself) applies the one rule below.
"""

from collections.abc import Iterable, Sequence
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession


async def second_signature_via_api(session: AsyncSession, company_id: UUID, order_ids: Sequence[str]) -> set[str]:
  """secondSignatureViaApi: the orders, of those given, whose move to awaiting_second_signer recorded that the bank takes
  the second signature through the API."""
  if not order_ids:
    return set()
  rows = await session.execute(
    text("""
      SELECT payment_order_id FROM payment_order_events
      WHERE company_id = :c AND event_type = 'status_changed' AND to_status = 'awaiting_second_signer'
        AND payment_order_id IN :ids AND detail -> 'second_signature_via_api' = 'true'::jsonb
    """).bindparams(bindparam("ids", expanding=True)),
    {"c": company_id, "ids": [UUID(str(i)) for i in order_ids]},
  )
  return {str(order_id) for order_id in rows.scalars()}


def second_signature_here(waiting: Iterable[str], via_api: set[str]) -> bool:
  """secondSignatureHere: the second signature of a signing is given here when the bank said the API for every payment of
  it that waits. It signs the whole basket at once, so one answer covers them all."""
  ids = list(waiting)
  return len(ids) > 0 and all(i in via_api for i in ids)
