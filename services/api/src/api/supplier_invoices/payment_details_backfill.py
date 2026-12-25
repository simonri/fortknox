"""Give a supplier the payment details its scanned or Peppol-delivered invoice carries: port of
src/lib/supplier-invoices/payment-details-backfill.ts (purchasing.api.06, at f55bc8614).

The extraction reads the supplier's bankgiro, plusgiro, IBAN and BIC with everything else on the invoice. A supplier
that lacks one takes it from the invoice, so its invoices can go into a betalfil. Each detail is validated on its own
(payments' payment_details.py), nothing invalid is stored, and a value already on the supplier is never overwritten.
"""

from collections.abc import Mapping
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.common.zod import js_trim
from api.transactions.payments.payment_details import SupplierPaymentDetails, clean_supplier_payment_details

type PaymentColumn = Literal["bankgiro", "plusgiro", "iban", "bic"]

_COLUMNS: tuple[PaymentColumn, ...] = ("bankgiro", "plusgiro", "iban", "bic")


def inbox_stated_payment_details(extracted_data: Any) -> SupplierPaymentDetails | None:
  """What an inbox item's extraction (the scan, or Peppol's PaymentMeans) says the invoice is paid to. The one reading for
  every door that registers a supplier invoice from an inbox item, so no door can keep less of it than another.
  Unvalidated: stated_payee_columns and the backfill validate."""
  supplier = extracted_data.get("supplier") if isinstance(extracted_data, Mapping) else None
  if not isinstance(supplier, Mapping):
    return None

  def read(key: str) -> str | None:
    value = supplier.get(key)
    return value if isinstance(value, str) and js_trim(value) else None

  details: SupplierPaymentDetails = {"bankgiro": read("bankgiro"), "plusgiro": read("plusgiro"), "iban": read("iban"), "bic": read("bic")}
  return details if any(value is not None for value in details.values()) else None


def plan_supplier_payment_backfill(existing: Mapping[str, Any], details: Mapping[str, Any] | None) -> SupplierPaymentDetails:
  """Which of the cleaned details the supplier row still lacks. Existing values are never overwritten: a person who
  typed a bankgiro by hand is right over a scan, and a supplier that changed giro is told through the supplier card."""
  clean = clean_supplier_payment_details(details)
  plan: SupplierPaymentDetails = {}
  for key in _COLUMNS:
    if clean.get(key) and not js_trim(existing.get(key) or ""):
      plan[key] = clean[key]
  return plan


async def backfill_supplier_payment_details(
  session: AsyncSession, company_id: UUID | str, supplier_id: str, details: Mapping[str, Any] | None
) -> SupplierPaymentDetails:
  """Write the details the supplier lacks. Returns the columns written, empty when there was nothing to add. Never
  raises a database error: a failed backfill must not stop the invoice that carried it."""
  clean = clean_supplier_payment_details(details)
  if not clean:
    return {}
  params = {"id": str(supplier_id), "c": str(company_id)}
  found = await attempt(
    session,
    "SELECT bankgiro, plusgiro, iban, bic FROM suppliers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    params,
  )
  if found.error is not None or found.first is None:
    return {}
  current = found.first
  plan = plan_supplier_payment_backfill(current, clean)
  if not plan:
    return {}
  # Every column is written, the untouched ones with the value they already hold.
  values = {key: plan[key] if key in plan else current.get(key) for key in _COLUMNS}
  updated = await attempt(
    session,
    """UPDATE suppliers SET bankgiro = :bankgiro, plusgiro = :plusgiro, iban = :iban, bic = :bic
        WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)""",
    {**params, **values},
  )
  return {} if updated.error is not None else plan
