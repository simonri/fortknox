"""Retroactive supplier-invoice match (port of lib/invoices/supplier-invoice-handler.ts).

When a supplier invoice is registered or approved, recent unmatched expense transactions are scanned for the bank
payment that settles it: a Bankgiro payment is often imported before the invoice is registered, and nothing re-matched
it afterwards. Reuses invoicing's findSupplierInvoiceMatch scorer, so the two directions (this one and ingest's
forward match) never score differently.

Writes a SUGGESTION (potential_supplier_invoice_id), never an auto-link: the user reviews and posts the verifikat.
This handler never creates a journal entry. No subscriber books on supplier_invoice.confirmed: the registration entry
is posted by the flow that creates the invoice, and a deferred one by the explicit Bokför step.

Every read and write is scoped by the event's company_id: Accounted runs them on the service-role client, because the
event fires from whatever registered or approved the invoice (the dashboard, v1, MCP, a webhook). The session is the
emitting transaction's, whichever of those it is, without its user: a viewer the attest policy names may approve, and
the triggers refuse a viewer's own session the suggestion.
"""

from collections.abc import Callable
from dataclasses import replace
from datetime import date
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso, days_between_iso
from api.common.db.context import DBContext, current_db_context, set_session_context
from api.common.js_error import error_message
from api.events.bus import EventBus, event_bus
from api.events.types import SupplierInvoiceApproved, SupplierInvoiceRegistered
from api.invoices import service as invoicing
from api.money import to_double

log = structlog.get_logger("supplier-invoice-handler")


def _iso(value: Any) -> Any:
  return value.isoformat() if isinstance(value, date) else value


def _row(row: Any) -> dict[str, Any]:
  return {key: _iso(value) for key, value in dict(row).items()}


async def handle_supplier_invoice_retro_match(payload: SupplierInvoiceRegistered | SupplierInvoiceApproved, session: AsyncSession | None) -> None:
  """handleSupplierInvoiceRetroMatch: suggest the best unmatched expense transaction of the last ~90 days for the
  invoice (highest confidence, ties to the payment closest to the invoice date). Best effort: never raises."""
  company_id, user_id = payload.company_id, payload.user_id
  if session is None:
    return
  own = current_db_context(session) or DBContext()
  try:
    async with session.begin_nested():
      await set_session_context(session, replace(own, user_id=None, acting_user_id=own.user_id or own.acting_user_id))
      await _retro_match(session, payload.supplier_invoice, company_id, user_id)
  except Exception as err:
    # Never break invoice registration: this is a best-effort convenience.
    log.error("Retroactive supplier-invoice match failed:", error=error_message(err))  # noqa: TRY400 - the TS log.error, no traceback
  finally:
    await set_session_context(session, own)


async def _retro_match(session: AsyncSession, supplier_invoice: dict[str, Any], company_id: str, user_id: str) -> None:
  # Re-fetch with the supplier relation (the scorer reads bankgiro/plusgiro/name): the payload may be stale.
  found = (
    (
      await session.execute(
        text("SELECT * FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
        {"id": str(supplier_invoice["id"]), "c": company_id},
      )
    )
    .mappings()
    .first()
  )
  if not found:
    return
  invoice = _row(found)
  supplier = None
  if invoice.get("supplier_id"):
    # Scoped like the TS's RLS-filtered embed (supplier:suppliers(*)): raw SQL bypasses the CompanyScoped criteria.
    supplier_row = (
      (
        await session.execute(
          text("SELECT * FROM suppliers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
          {"id": str(invoice["supplier_id"]), "c": company_id},
        )
      )
      .mappings()
      .first()
    )
    supplier = _row(supplier_row) if supplier_row else None
  invoice["supplier"] = supplier

  if invoice.get("status") not in ("registered", "approved"):
    return
  remaining = invoice.get("remaining_amount")
  if to_double(remaining if remaining is not None else invoice["total"]) <= 0:
    return
  if invoice.get("transaction_id"):
    return  # already settled by a bank transaction

  # Idempotency: a transaction already pointing at this invoice (a prior retro run, or ingest's forward match).
  linked_count = (
    await session.execute(
      text("SELECT count(*) FROM transactions WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = CAST(:id AS uuid)"),
      {"c": company_id, "id": str(invoice["id"])},
    )
  ).scalar_one()
  if linked_count and linked_count > 0:
    return

  # ~90 days before the invoice/due date covers normal terms and the early-payment case.
  anchor = invoice.get("invoice_date") or invoice.get("due_date")
  if not anchor:
    return
  low_date = add_days_iso(str(anchor)[:10], -90)

  candidates = [
    _row(row)
    for row in (
      await session.execute(
        text("""
          SELECT * FROM open_bank_rows
           WHERE company_id = CAST(:c AS uuid)
             AND supplier_invoice_id IS NULL AND potential_supplier_invoice_id IS NULL
             AND amount < 0 AND date >= :low
           ORDER BY date DESC
           LIMIT 200
        """),
        {"c": company_id, "low": date.fromisoformat(low_date)},
      )
    ).mappings()
  ]
  if not candidates:
    return

  best: dict[str, Any] | None = None
  for tx in candidates:
    match = invoicing.find_supplier_invoice_match(tx, [invoice])
    if not match:
      continue
    closer = (
      best is not None
      and match["confidence"] == best["confidence"]
      and abs(days_between_iso(str(anchor)[:10], tx["date"])) < abs(days_between_iso(str(anchor)[:10], best["tx"]["date"]))
    )
    if best is None or match["confidence"] > best["confidence"] or closer:
      best = {"tx": tx, "confidence": match["confidence"], "matchMethod": match["matchMethod"]}

  if best is None:
    return

  # Suggestion only; the supplier_invoice_id guard avoids a race with a link made between the scan and this write.
  suggested = await session.execute(
    text("""
      UPDATE transactions SET potential_supplier_invoice_id = CAST(:inv AS uuid)
       WHERE id = CAST(:tx AS uuid) AND company_id = CAST(:c AS uuid) AND supplier_invoice_id IS NULL
      RETURNING id
    """),
    {"inv": str(invoice["id"]), "tx": str(best["tx"]["id"]), "c": company_id},
  )
  # Linked between the scan and the write: nothing was suggested, so nothing is logged as suggested.
  if suggested.first() is None:
    return
  await invoicing.log_match_event(
    session,
    user_id,
    best["tx"]["id"],
    "auto_suggested",
    {"supplierInvoiceId": invoice["id"], "matchConfidence": best["confidence"], "matchMethod": best["matchMethod"]},
  )


def register_supplier_invoice_handler(bus: EventBus = event_bus) -> Callable[[], None]:
  """registerSupplierInvoiceHandler: the retro match on .registered and .approved; returns the combined unsubscribe."""
  unsubscribers = [
    bus.on("supplier_invoice.registered", handle_supplier_invoice_retro_match, consumer_id="supplier-invoice-retro-match"),
    bus.on("supplier_invoice.approved", handle_supplier_invoice_retro_match, consumer_id="supplier-invoice-retro-match"),
  ]

  def unsubscribe() -> None:
    for unsub in unsubscribers:
      unsub()

  return unsubscribe
