"""Booking settled skattekonto rows (extensions/general/skatteverket/lib/skattekonto-booking.ts, skatteverket.api.04).

Typed stub: only the two booking doors, added by assets.tests.02 (stubs/assets.csv) for
tests/assets/test_pg_posting_parity_tax_assets.py. The skatteverket module replaces them with the port.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

_SOURCE = "src/extensions/general/skatteverket/lib/skattekonto-booking.ts:"


async def bokfor_skattekonto_transaction(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, transaction_id: str) -> dict[str, Any]:
  """bokforSkattekontoTransaction: the row's verifikat as a draft for review, linked back to the row. The owner adds the
  rule context and options (requireSettled, voucherSeries, duplicateReason)."""
  raise PortStub(_SOURCE + "bokforSkattekontoTransaction")


async def bokfor_skattekonto_transactions_batch(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, ids: list[str]) -> dict[str, Any]:
  """bokforSkattekontoTransactionsBatch: draft and commit per row, `{results, summary}` (SkattekontoBatchResult, the
  route's JSON). A row that fails is reported in its result and never raises. The owner adds the options
  (allowDuplicateIds, duplicateReason, voucherSeries)."""
  raise PortStub(_SOURCE + "bokforSkattekontoTransactionsBatch")
