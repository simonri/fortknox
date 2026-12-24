"""The events a committed batch allocation (samlingsbetalning) owes its subscribers (port of
src/lib/transactions/batch-allocation-events.ts, ported early by banking.api.02 for POST /transactions/{id}/match-batch).

Per allocation the match_batch_allocate RPC reports:
  - invoice.match_confirmed / supplier_invoice.match_confirmed, always;
  - invoice.paid / supplier_invoice.paid when THIS allocation settled the invoice in full (the RPC locks each invoice
    FOR UPDATE and refuses one that is not open, so a 'paid' status in its result is this call's transition).

Shared by every door that runs the RPC. Best-effort: the RPC has committed, so nothing here raises.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.port_stub import PortStub
from api.events.bus import event_bus
from api.events.types import InvoiceMatchConfirmed, SupplierInvoiceMatchConfirmed, event
from api.invoices import service as invoices
from api.invoices.customer_loss_doubtful import release_doubtful_reserve_after_change


async def _maybe_single(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """`.maybeSingle()` with its error unread: the row, or None."""
  try:
    async with session.begin_nested():
      row = (await session.execute(text(sql), params)).mappings().first()
  except DBAPIError:
    return None
  return pg_row(row) if row else None


async def _applied_payment_amount(session: AsyncSession, table: str, company_id: Any, alloc: Mapping[str, Any]) -> Any:
  """The amount the allocation applied to the invoice, in the INVOICE currency: the payment row the RPC wrote carries
  it (it differs from the allocated amount on a cross-currency allocation and on an absorbed öre residual). Falls back
  to the allocated amount when the row cannot be read."""
  if alloc.get("payment_id"):
    row = await _maybe_single(
      session, f"SELECT amount FROM {table} WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": str(alloc["payment_id"]), "c": company_id}
    )
    amount = row.get("amount") if row else None
    if amount is not None:
      try:
        number = Decimal(str(amount))
      except InvalidOperation:
        number = None
      if number is not None and number.is_finite():
        return amount
  return alloc.get("amount") if alloc.get("amount") is not None else 0


async def emit_batch_allocation_events(session: AsyncSession, params: Mapping[str, Any], log: Any) -> None:
  """`params` {companyId, userId, transactionId, allocations}."""
  company_id, user_id, transaction_id = params["companyId"], params["userId"], params["transactionId"]
  allocations: Sequence[Mapping[str, Any]] = params["allocations"]

  # The RPC already updated the transaction; re-read it for the payloads.
  tx = await _maybe_single(session, "SELECT * FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": str(transaction_id), "c": company_id})
  if not tx:
    log.warning("match_batch events skipped: transaction re-read returned nothing", companyId=str(company_id), transactionId=str(transaction_id))
    return

  for alloc in allocations:
    try:
      if alloc.get("kind") == "customer_invoice" and alloc.get("invoice_id"):
        invoice = await _maybe_single(
          session, "SELECT * FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": str(alloc["invoice_id"]), "c": company_id}
        )
        if not invoice:
          continue
        await event_bus.emit(
          event(InvoiceMatchConfirmed(invoice=invoice, transaction=tx, user_id=str(user_id), company_id=str(company_id))),
          session=session,
        )
        if alloc.get("status") == "paid":
          await invoices.emit_invoice_paid_if_settled(
            session,
            {
              "newStatus": alloc["status"],
              "invoice": invoice,
              "paymentAmount": await _applied_payment_amount(session, "invoice_payments", company_id, alloc),
              "paymentDate": tx["date"],
              "userId": str(user_id),
              "companyId": str(company_id),
            },
          )
        # A befarad kundförlust reserve the payment made unnecessary comes back (Dr 1519 / Cr 6352), as on every other payment
        # path. Never raises.
        await release_doubtful_reserve_after_change(
          session, company_id, user_id, {"invoiceId": alloc["invoice_id"], "entryDate": tx["date"], "trigger": "payment"}
        )
      elif alloc.get("kind") == "supplier_invoice" and alloc.get("supplier_invoice_id"):
        supplier_invoice = await _maybe_single(
          session,
          "SELECT * FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = :c",
          {"id": str(alloc["supplier_invoice_id"]), "c": company_id},
        )
        if not supplier_invoice:
          continue
        await event_bus.emit(
          event(SupplierInvoiceMatchConfirmed(supplier_invoice=supplier_invoice, transaction=tx, user_id=str(user_id), company_id=str(company_id))),
          session=session,
        )
        if alloc.get("status") == "paid":
          await invoices.emit_supplier_invoice_paid_if_settled(
            session,
            {
              "newStatus": alloc["status"],
              "supplierInvoice": supplier_invoice,
              "paymentAmount": await _applied_payment_amount(session, "supplier_invoice_payments", company_id, alloc),
              "userId": str(user_id),
              "companyId": str(company_id),
            },
          )
    except PortStub:
      raise
    except Exception as err:
      log.warning("match_batch event emission failed", error=str(err))
