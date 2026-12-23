"""The question before a bank row is booked by category into a momsperiod whose declaration is already filed
(src/lib/transactions/filed-vat-categorize.ts, banking.api.18). Stub (PLAN 4.10), needed by purchasing.delta.05 (POST
/items/bulk-book of the invoice inbox); banking's port of the file, already on port/banking, replaces this one."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def filed_period_categorize_warning(
  session: AsyncSession,
  user_id: UUID | str,
  company_id: UUID | str,
  transaction_id: str,
  booking: Mapping[str, Any],
  *,
  log: Any,
  subject: str = "bank_row",
  **booking_options: Any,
) -> dict[str, Any] | None:
  """filedPeriodCategorizeWarning: the VoucherWarning the person has to confirm before the row is booked, or None. Never
  raises when ported: a check that cannot be made is None, logged. `booking_options` are categorize_transaction's own."""
  raise PortStub("src/lib/transactions/filed-vat-categorize.ts:filedPeriodCategorizeWarning")
