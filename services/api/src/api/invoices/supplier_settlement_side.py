"""src/lib/invoices/supplier-settlement-side.ts (invoicing.api.12, ported early by invoicing.api.04): which line of a
posted verifikat settles a supplier invoice.

The rule lives once, in purchasing's `supplier_invoice_settlement_side` function, which the
link_supplier_invoice_to_voucher RPC reads too, so what the matcher offers and what the RPC accepts cannot drift:

  ap_debit     the 244x debit: faktureringsmetoden, and any invoice that carries a registration verifikat.
  bank_credit  the 19xx credit: a kontantmetod company's invoice with no registration verifikat, where Dr cost,
               Dr 2641 / Cr 19xx IS the whole booking.
"""

from dataclasses import dataclass
from typing import Any, Literal

import structlog
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.supplier_invoices import service as supplier_invoices_service

log = structlog.get_logger("supplier-settlement-side")

type SupplierSettlementSideName = Literal["ap_debit", "bank_credit"]


@dataclass(frozen=True, slots=True)
class SupplierSettlementSide:
  side: SupplierSettlementSideName
  account_prefix: str
  """BAS account prefix of the settlement line: '244' or '19'."""
  entry_side: Literal["debit", "credit"]
  """Which ledger column carries the settlement amount."""


# The side every supplier invoice had before 20260921190300, and the answer when the function cannot be read.
AP_DEBIT_SIDE = SupplierSettlementSide(side="ap_debit", account_prefix="244", entry_side="debit")


async def resolve_supplier_settlement_side(session: AsyncSession, company_id: Any, supplier_invoice_id: Any) -> SupplierSettlementSide:
  error: str | None = None
  row: dict[str, Any] | None = None
  try:
    async with session.begin_nested():
      row = await supplier_invoices_service.supplier_invoice_settlement_side(session, supplier_invoice_id, company_id)
  except DBAPIError as e:
    error = pg_error_message(e)

  known = (
    row is not None
    and row.get("settlement_side") in ("ap_debit", "bank_credit")
    and isinstance(row.get("account_prefix"), str)
    and len(row["account_prefix"]) > 0
    and row.get("entry_side") in ("debit", "credit")
  )
  if error is not None or row is None or not known:
    # A kontantmetod company would silently get the 244x search and an empty candidate list: make it visible.
    log.warning(
      "settlement side unavailable; falling back to the 244x debit", companyId=str(company_id), supplierInvoiceId=str(supplier_invoice_id), message=error
    )
    return AP_DEBIT_SIDE
  assert row is not None
  return SupplierSettlementSide(side=row["settlement_side"], account_prefix=row["account_prefix"], entry_side=row["entry_side"])
