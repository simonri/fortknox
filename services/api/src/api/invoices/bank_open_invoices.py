"""The open customer invoices as the bank side asks for them (src/lib/invoices/bank-open-invoices.ts).

Typed stub (RULINGS 1), needed by platform.api.09 (api.common.composition.open_invoices); invoicing.api.21 ports it.
find_categorize_interception has its TS body: banking.delta.17's categorize service asks it on every booking.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import port_stub_callable
from api.transactions import invoice_match_suggestion
from api.transactions.open_invoices import OpenInvoices

_SOURCE = "src/lib/invoices/bank-open-invoices.ts:bankOpenInvoices"


async def _find_categorize_interception(session: AsyncSession, company_id: UUID | str, input_: Mapping[str, Any], log: Any) -> dict[str, Any] | None:
  return await invoice_match_suggestion.find_invoice_match_suggestion(session, company_id, input_, log)


BANK_OPEN_INVOICES = OpenInvoices(
  load_customer_invoice_pool=port_stub_callable(_SOURCE),
  suggest_split_parts=port_stub_callable(_SOURCE),
  find_categorize_interception=_find_categorize_interception,
)
