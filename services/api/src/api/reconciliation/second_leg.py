"""Which verifikat are a second leg on one bank account: rows of its other bank accounts hold it, none of this one does
(port of src/lib/reconciliation/second-leg.ts, 20261129103517).

A verifikat with lines on two accounts that both carry bank rows (a transfer between own accounts, a card or a payout
account) is booked on each by that account's own row. A row on another cash account books that account's line, never this
one. The answer is the bank matcher's candidate read (bank_account_unlinked_lines, its linked_elsewhere), so a door that
judges one verifikat against one row asks it here instead of deciding from the links itself.
"""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.reconciliation.candidates import bank_account_unlinked_lines, read_candidate_slices


async def read_second_legs(session: AsyncSession, company_id: UUID | str, account_number: str, entry_ids: Sequence[UUID | str]) -> set[str]:
  """The verifikat among `entry_ids` (distinct) whose line on `account_number` is a second leg. A failed read raises;
  the caller decides what a missing answer means at its door."""
  lines = await read_candidate_slices(
    lambda part: bank_account_unlinked_lines(session, company_id, account_number, None, None, part), [UUID(str(i)) for i in entry_ids]
  )
  return {line["journal_entry_id"] for line in lines if line["linked_elsewhere"] is True}
