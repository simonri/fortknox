"""The invoice blocks' answer to the bank side's open-invoice questions (port of src/lib/invoices/bank-open-invoices.ts, ported
ahead by banking.delta.18; contract api.transactions.open_invoices, wiring api.common.composition.open_invoices)."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices import invoice_matching, part_invoice_suggestions
from api.transactions import invoice_match_suggestion
from api.transactions.open_invoices import OpenInvoices


async def _load_customer_invoice_pool(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  return await invoice_matching.load_invoice_match_pool(session, company_id)


def _suggest_split_parts(input_: Mapping[str, Any]) -> list[Any]:
  return part_invoice_suggestions.suggest_part_invoices(input_)


async def _find_categorize_interception(session: AsyncSession, company_id: UUID | str, input_: Mapping[str, Any], log: Any) -> dict[str, Any] | None:
  return await invoice_match_suggestion.find_invoice_match_suggestion(session, company_id, input_, log)


BANK_OPEN_INVOICES = OpenInvoices(
  load_customer_invoice_pool=_load_customer_invoice_pool,
  suggest_split_parts=_suggest_split_parts,
  find_categorize_interception=_find_categorize_interception,
)
