"""Bank-booking locks and context: the SQL helpers lock_cash_account_booking_state and capture_bank_booking_context
(db_objects: banking, python_service). Stubs (PLAN 4.10) at the path banking's port uses, so banking's merge replaces
them: reconciliation's match_batch_allocate calls both before it books.
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def lock_cash_account_booking_state(session: AsyncSession, company_id: UUID | str) -> None:
  """lock_cash_account_booking_state(p_company_id): the company's cash-account lock (lock_cash_account_company), then
  its bank connections and cash accounts FOR SHARE in id order, so a booking sees a stable settlement topology."""
  raise PortStub("function:lock_cash_account_booking_state")


async def capture_bank_booking_context(session: AsyncSession, company_id: UUID | str, transaction_ids: Sequence[Any]) -> list[dict[str, Any]]:
  """capture_bank_booking_context(p_company_id, p_transaction_ids): one entry per transaction (id order, locked FOR
  UPDATE) {transaction_id, cash_account_id, date, amount, currency, settlement_account}. A row on a cash account settles
  on that account's ledger; a row without one on the company's only enabled account in its currency, else 1930."""
  raise PortStub("function:capture_bank_booking_context")
