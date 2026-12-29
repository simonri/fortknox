"""The Stripe balance-transaction feed (src/extensions/general/stripe/lib/transaction-sync.ts).

Stub (PLAN 4.10): webshops.api.03 ports the file. Needed by webshops.api.01 and webshops.api.02."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.logging import Logger

STRIPE_LEDGER_ACCOUNT = "1686"
"""BAS ledger account for the Stripe balance cash account."""


@dataclass(slots=True)
class StripeTransactionSyncSummary:
  fetched: int = 0
  """Balance transactions listed from Stripe."""
  imported: int = 0
  """New inbox rows inserted."""
  duplicates: int = 0
  """Rows skipped by external_id / content dedup."""
  errors: int = 0
  foreign_currency: int = 0
  """Processed balance transactions left out for not being in SEK."""
  deadline_reached: bool = False
  """The run stopped before the end of its range (the caller's time budget, or the per-run bound). The cursor holds what was
  ingested, and the next run goes on from there."""
  revoked: bool = False
  """The connection turned out to be revoked upstream."""

  def to_wire(self) -> dict[str, Any]:
    """The summary as the manual routes answer it: the flags only when they are set."""
    return {
      "fetched": self.fetched,
      "imported": self.imported,
      "duplicates": self.duplicates,
      "errors": self.errors,
      "foreignCurrency": self.foreign_currency,
      **({"deadlineReached": True} if self.deadline_reached else {}),
      **({"revoked": True} if self.revoked else {}),
    }


async def sync_stripe_balance_transactions(
  session: AsyncSession, connection: dict[str, Any], log: Logger | None = None, deadline_ms: float | None = None, *, fair_share: bool = False
) -> StripeTransactionSyncSummary:
  """`log` None: the module's own logger."""
  raise PortStub("src/extensions/general/stripe/lib/transaction-sync.ts:syncStripeBalanceTransactions")
