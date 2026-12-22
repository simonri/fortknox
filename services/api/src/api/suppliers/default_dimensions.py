"""A supplier's default dimension bag (suppliers.default_dimensions, accounted#144) and the one rule that applies it: a
new supplier invoice takes it as its own default_dimensions when the request names none (port of
src/lib/suppliers/default-dimensions.ts).

A bag sent with the invoice, {} included, is the override: the supplier's default never merges into it. On a line the
most specific tag wins: an account's fixed dimension rule, then the item's own bag, then the invoice's bag (sent, else
this default), then an account's default rule. Not read by a credit note (it copies the invoice it credits), an
invoice registered against a booked verifikat (it takes that verifikat's tags) or a migration import.

tolerateMissingDefaultDimensions has no counterpart: it bridged the hours between Vercel serving new code and CI adding
the column, and here the API never starts before its migrations have run.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.dimensions.errors import DIMENSION_VALIDATION_FAILED, DimensionValidationError
from api.dimensions.resolver import LineDimensions, coerce_dimensions_bag, validate_entry_dimensions


def supplier_default_dimensions(supplier: Mapping[str, Any] | None) -> LineDimensions:
  """The supplier's default bag, normalized; {} for none."""
  return coerce_dimensions_bag(supplier.get("default_dimensions") if supplier else None) or {}


def invoice_default_dimensions(requested: Mapping[str, str] | None, supplier: Mapping[str, Any] | None) -> LineDimensions:
  """The invoice-level bag a new supplier invoice is registered with: the bag the request sent, {} included, else the
  supplier's default."""
  if requested is not None:
    return coerce_dimensions_bag(requested) or {}
  return supplier_default_dimensions(supplier)


async def refuse_unknown_supplier_dimensions(session: AsyncSession, company_id: UUID, bag: LineDimensions) -> OperationOutcome | None:
  """A bag about to be stored on a supplier, refused when a company with dimensions enabled does not have its codes as
  active registry values: the engine's own judgement of an invoice carrying it, made when the default is set instead
  of on every invoice after it. None passes."""
  if not bag:
    return None
  try:
    await validate_entry_dimensions(session, company_id, [{"dimensions": bag}])
  except DimensionValidationError as err:
    return OperationOutcome(ok=False, code=DIMENSION_VALIDATION_FAILED, details={"field": "default_dimensions", "issues": err.issues}, message_sv=err.message)
  return None
