"""src/lib/invoices/batch-cash-method-guard.ts (invoicing.api.03): the kontantmetoden guard for the samlingsbetalning
(the match_batch_allocate RPC).

The RPC settles every allocation as a pure clearing entry (customer invoices credited to 1510, supplier invoices
debited to 2440), which is correct only when the invoice already sits on the ledger. Under kontantmetoden nothing is
booked at issue, so a batch over such invoices would book the bank movement against an empty 1510/2440 and the sale or
purchase, with its moms, would never reach the ledger. The per-invoice paths book these through the generated cash
entries, so the batch refuses and routes there.

The invoice's own booking state decides, not only the company setting: an invoice booked at issue before a switch to
kontantmetoden still has a receivable/payable to clear, so the batch stays allowed for it.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.invoices.rows import select_one


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  return [pg_row(r) for r in (await session.execute(text(sql), params)).mappings().all()]


def _unique(values: Sequence[Any]) -> list[str]:
  return list(dict.fromkeys(str(v) for v in values))


async def find_cash_method_unbooked_allocations(session: AsyncSession, company_id: Any, allocations: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  """findCashMethodUnbookedAllocations: under kontantmetoden, the allocations whose invoice has no booking yet,
  {ok: True, unbooked: [{kind, id, invoice_number}]}; {ok: False, error} on a lookup failure so callers fail closed."""
  try:
    async with session.begin_nested():
      settings = await select_one(session, "SELECT accounting_method FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
  except DBAPIError as error:
    return {"ok": False, "error": error}
  # No settings row: the historical default is accrual, same as every other booking path.
  if ((settings or {}).get("accounting_method") or "accrual") != "cash":
    return {"ok": True, "unbooked": []}

  customer_ids = _unique([a["invoice_id"] for a in allocations if a.get("kind") == "customer_invoice" and a.get("invoice_id")])
  supplier_ids = _unique([a["supplier_invoice_id"] for a in allocations if a.get("kind") == "supplier_invoice" and a.get("supplier_invoice_id")])

  unbooked: list[dict[str, Any]] = []

  if customer_ids:
    try:
      async with session.begin_nested():
        rows = await _rows(
          session,
          "SELECT id, invoice_number, journal_entry_id FROM invoices WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = CAST(:c AS uuid)",
          {"ids": customer_ids, "c": str(company_id)},
        )
    except DBAPIError as error:
      return {"ok": False, "error": error}
    unbooked.extend({"kind": "customer_invoice", "id": row["id"], "invoice_number": row["invoice_number"]} for row in rows if not row["journal_entry_id"])

  if supplier_ids:
    try:
      async with session.begin_nested():
        rows = await _rows(
          session,
          "SELECT id, supplier_invoice_number, registration_journal_entry_id FROM supplier_invoices "
          + "WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = CAST(:c AS uuid)",
          {"ids": supplier_ids, "c": str(company_id)},
        )
    except DBAPIError as error:
      return {"ok": False, "error": error}
    unbooked.extend(
      {"kind": "supplier_invoice", "id": row["id"], "invoice_number": row["supplier_invoice_number"]}
      for row in rows
      if not row["registration_journal_entry_id"]
    )

  return {"ok": True, "unbooked": unbooked}
