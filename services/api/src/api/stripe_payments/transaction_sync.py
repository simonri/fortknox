"""The Stripe balance-transaction feed (src/extensions/general/stripe/lib/transaction-sync.ts).

Stub (PLAN 4.10): webshops.api.03 ports the file. Needed by webshops.api.01."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.logging import Logger


@dataclass(slots=True)
class StripeTransactionSyncSummary:
  fetched: int = 0
  imported: int = 0
  duplicates: int = 0
  errors: int = 0
  foreign_currency: int = 0
  deadline_reached: bool = False
  revoked: bool = False


async def sync_stripe_balance_transactions(
  session: AsyncSession, connection: dict[str, Any], log: Logger, deadline_ms: int | None = None, *, fair_share: bool = False
) -> StripeTransactionSyncSummary:
  raise PortStub("src/extensions/general/stripe/lib/transaction-sync.ts:syncStripeBalanceTransactions")
