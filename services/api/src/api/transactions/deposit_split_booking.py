"""Ingest's plug-in point for booking a Bankgirot deposit split without a person
(src/lib/transactions/deposit-split-booking.ts).

Typed stub (RULINGS 1), copied by platform.api.09 because api.common.composition.deposit_split_booking answers it before
banking.api.18 ports the contract file; that chunk fills this module and closes the stubs row.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class DepositSplitBooking:
  is_on: Callable[..., Awaitable[bool]]
  """is_on(session, company_id): the company's customer payment auto-book switch."""
  allocations: Callable[[Any, Any, Any], Any]
  """allocations(parts, suggestions, invoices) -> the exact-reference allocations, or None."""
  book: Callable[..., Awaitable[Any]]
  """book(ctx, transaction_id, allocations)."""
