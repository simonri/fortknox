"""The payment terms for a new customer (port of src/lib/customers/default-payment-terms.ts)."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.invoices.due_date import invoice_terms_for


async def resolve_default_payment_terms(session: AsyncSession, company_id: UUID | str, provided: Any) -> int:
  """The caller-provided value, then the company's own default (company_settings.invoice_default_days, the setting
  the invoice flow reads), then 30. Best effort on the settings read: a missing row or a failed query falls back to
  30 rather than failing the create. A provided value is any whole number of days from 0: 0 is betalning direkt
  (#2070), a choice, not "unset"."""
  if isinstance(provided, int | float) and not isinstance(provided, bool) and float(provided).is_integer() and provided >= 0:
    return int(provided)

  result = await attempt(session, "SELECT invoice_default_days FROM company_settings WHERE company_id = :c", {"c": str(company_id)})
  # .maybeSingle(): an error or more than one row reads as no row.
  data = result.rows[0] if result.error is None and len(result.rows) == 1 else None
  return invoice_terms_for(provided, data.get("invoice_default_days") if data is not None else None)
