"""Which verifikat are a second leg on one bank account: rows of its other bank accounts hold it, none of this one does
(port of src/lib/reconciliation/second-leg.ts, ported early by banking.delta.11 for the booking-time duplicate guard).

A verifikat with lines on two accounts that both carry bank rows (a transfer between own accounts, a card or a payout
account) is booked on each by that account's own row. The answer is the bank matcher's candidate read
(bank_account_unlinked_lines, its linked_elsewhere), so a door that judges one verifikat against one row asks it here
instead of deciding from the links itself. A read that fails raises; the caller decides what that means at its door.
"""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.reconciliation.candidates import bank_account_unlinked_lines


async def read_second_legs(session: AsyncSession, company_id: UUID | str, account_number: str, entry_ids: Sequence[str]) -> set[str]:
  """The verifikat among `entry_ids` whose line on `account_number` is a second leg."""
  if not entry_ids:
    return set()
  async with session.begin_nested():
    lines = await bank_account_unlinked_lines(session, company_id, account_number, None, None, [UUID(i) for i in entry_ids])
  return {str(line["journal_entry_id"]) for line in lines if line["linked_elsewhere"] is True}
