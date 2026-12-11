"""The ledger's plug-in point for the bank side's unbooked lines (src/lib/bookkeeping/unbooked-bank-lines.ts).

Typed stub (RULINGS 1), copied by platform.api.09 because api.common.composition.unbooked_bank_lines implements it before
bookkeeping.api.16 ports the contract file; that chunk fills this module (the lock guard that reads it) and closes the
stubs row.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class UnbookedBankLines:
  module: str
  """The lib/modules id of the block that answers (Accounted's module ids, verbatim)."""
  count: Callable[..., Awaitable[Any]]
  """count(session, company_id, *, from_date=None, to_date=None) -> {total, untriaged, business_unbooked}."""
