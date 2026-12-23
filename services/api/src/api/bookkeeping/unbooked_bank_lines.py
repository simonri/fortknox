"""Unbooked bank lines: the ledger's question to the bank side, "which bank lines dated in this range still owe the
books a verifikat?" (port of src/lib/bookkeeping/unbooked-bank-lines.ts).

The report data status asks it here; the period lock guard (count_unbooked_in_period) and the VAT close check still read
api.transactions.unbooked directly. The answer is the bank transactions block's: one definition of "no bookkeeping"
shared by all of them and the attention resource. This file is the ledger's side of the contract and imports nothing of
the bank side; the implementation is wired in api.common.composition.unbooked_bank_lines.
"""

from dataclasses import dataclass
from typing import Protocol, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession


class UnbookedBankLineCount(TypedDict):
  total: int
  untriaged: int
  """Never triaged: is_business IS NULL AND is_ignored = false."""
  business_unbooked: int
  """Triaged as a business event but anchored to no verifikat at all."""


class CountUnbookedBankLines(Protocol):
  async def __call__(self, session: AsyncSession, company_id: UUID | str, *, from_date: str | None = None, to_date: str | None = None) -> UnbookedBankLineCount:
    """Count the company's unbooked bank lines, optionally inside a range of inclusive YYYY-MM-DD bounds on the bank
    line's date. Raises on any query failure so a caller can fail closed: never 0 for a check that did not run."""
    ...


@dataclass(frozen=True, slots=True)
class UnbookedBankLines:
  module: str
  """The lib/modules id of the block that owns the code behind the answer (Accounted's module ids, verbatim)."""
  count: CountUnbookedBankLines
