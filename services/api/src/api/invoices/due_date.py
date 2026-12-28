"""Payment terms of a customer invoice: src/lib/invoices/due-date.ts (invoice_terms_for ported early by
parties.delta.03, load_invoice_terms by invoicing.delta.03)."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.rows import select_one


def _is_whole_days(value: Any) -> bool:
  # typeof value === 'number' && Number.isInteger(value) && value >= 0
  return isinstance(value, int | float) and not isinstance(value, bool) and value >= 0 and float(value).is_integer()


def invoice_terms_for(customer_terms: Any, company_default: Any) -> int:
  """The customer's terms, then the company default, then 30. 0 on the card is betalning direkt (#2070), a choice, not
  "unset". The company setting takes no 0: its form stores 30 for one."""
  if _is_whole_days(customer_terms):
    return int(customer_terms)
  return int(company_default) if _is_whole_days(company_default) and company_default > 0 else 30


async def load_invoice_terms(session: AsyncSession, company_id: UUID | str, customer_terms: Any) -> int:
  """invoice_terms_for at a door that has no settings row at hand: the company default is read only when the card has no
  terms. A failed read raises: a silent 30 would date the receivable wrong. A missing row is an answer."""
  if _is_whole_days(customer_terms):
    return int(customer_terms)
  async with session.begin_nested():
    settings = await select_one(session, "SELECT invoice_default_days FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
  return invoice_terms_for(customer_terms, (settings or {}).get("invoice_default_days"))
