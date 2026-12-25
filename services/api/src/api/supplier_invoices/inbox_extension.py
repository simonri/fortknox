"""The invoice inbox (Dokumentinkorg): the integration's API routes and its document.classified handler (port of
src/extensions/general/invoice-inbox/index.ts, purchasing.api.02; the former extension is part of the purchasing
module, enabled per deployment through api.integrations, PLAN 4.8).

Served by the /extensions/ext dispatcher at /extensions/ext/invoice-inbox/<path>, which refuses viewers on every write
method unless the route says viewer_may. The handlers live by group: api.supplier_invoices.inbox_upload_routes (manual
and signed uploads, retry), inbox_item_routes (the item workqueue, booking, purchases, received-mail history),
inbox_address_routes (the shared address) and inbox_inbound_route (the inbound mail webhook).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.integrations.types import ApiRouteDefinition, Extension, ExtensionContext, ExtensionEventHandler
from api.supplier_invoices import inbox_address_routes as addresses
from api.supplier_invoices import inbox_inbound_route as inbound_route
from api.supplier_invoices import inbox_item_routes as items
from api.supplier_invoices import inbox_upload_routes as uploads
from api.supplier_invoices.inbox_common import extension_log
from api.supplier_invoices.inbox_delivery import file_inbox_delivery
from api.supplier_invoices.route_from_arkiv import route_classified_document


@asynccontextmanager
async def _session(ctx: ExtensionContext | None) -> AsyncIterator[AsyncSession]:
  """The emitter's session when the registry hands one over, else one of the handler's own (the TS's service
  client), committed at the end."""
  if ctx is not None:
    yield ctx.session
    return
  from api.worker import AsyncSessionMaker

  async with AsyncSessionMaker() as session:
    yield session
    await session.commit()


async def handle_document_classified(payload: Any, ctx: ExtensionContext | None) -> None:
  """Arkiv said what a document is: queue a receipt or invoice that came in another way, release what is not booked
  from here, and carry a person's type onto the item already queued. A failure raises to the event bus, which logs it
  as an error with the event type and this handler's name and keeps it from the classifier."""
  document_id = str(payload.document.id)
  async with _session(ctx) as session:
    outcome = await route_classified_document(
      session,
      document_id=document_id,
      company_id=str(payload.company_id),
      user_id=str(payload.user_id) if payload.user_id else None,
      doc_type=payload.doc_type,
      admission=payload.admission,
      decided_by=payload.decided_by,
    )
  if outcome in ("queued", "requeued", "retyped", "routed_to_arkiv", "duplicate_of_queued_or_booked"):
    extension_log.info("routed classified document", {"doc": document_id, "docType": payload.doc_type, "outcome": outcome})


invoice_inbox_extension = Extension(
  id="invoice-inbox",
  name="Dokumentinkorg",
  version="3.0.0",
  # Registry-resolved services for core callers (core cannot import the extension): the v1 partner door,
  # POST /api/v1/companies/{id}/inbox-items. Contract: api.documents.partner_delivery.InvoiceInboxServices.
  services={"file_inbox_delivery": file_inbox_delivery},
  event_handlers=[ExtensionEventHandler(event_type="document.classified", handler=handle_document_classified)],
  api_routes=[
    ApiRouteDefinition(method="POST", path="/upload", handler=uploads.upload),
    ApiRouteDefinition(method="POST", path="/upload/create", handler=uploads.upload_create),
    ApiRouteDefinition(method="POST", path="/upload/complete", handler=uploads.upload_complete),
    ApiRouteDefinition(method="GET", path="/items", handler=items.list_items),
    ApiRouteDefinition(method="GET", path="/items/:id/credit-target", handler=items.item_credit_target),
    ApiRouteDefinition(method="GET", path="/items/:id", handler=items.get_item),
    ApiRouteDefinition(method="PATCH", path="/items/:id/fields", handler=items.update_item_fields),
    ApiRouteDefinition(method="PUT", path="/items/:id/purchase-category", handler=items.set_purchase_category, require_write=True),
    ApiRouteDefinition(method="POST", path="/items/:id/match-transaction", handler=items.match_transaction),
    ApiRouteDefinition(method="POST", path="/items/:id/unmatch-transaction", handler=items.unmatch_transaction),
    ApiRouteDefinition(method="POST", path="/items/:id/retry-extraction", handler=uploads.retry_extraction),
    ApiRouteDefinition(method="GET", path="/inbox/address", handler=addresses.inbox_address),
    ApiRouteDefinition(method="POST", path="/inbox/rotate", handler=addresses.rotate_inbox),
    ApiRouteDefinition(method="POST", path="/inbox/previous/stop", handler=addresses.stop_previous_address),
    ApiRouteDefinition(method="POST", path="/inbound", handler=inbound_route.inbound, skip_auth=True),
    ApiRouteDefinition(method="GET", path="/inbound-history", handler=items.inbound_history),
    ApiRouteDefinition(method="DELETE", path="/items/:id", handler=items.delete_item),
    ApiRouteDefinition(method="POST", path="/items/:id/convert", handler=items.convert_item),
    ApiRouteDefinition(method="POST", path="/items/:id/book-direct", handler=items.book_direct),
    ApiRouteDefinition(method="POST", path="/items/bulk-book", handler=items.bulk_book),
    # Computes a proposal from reads only; nothing is written.
    ApiRouteDefinition(method="POST", path="/items/:id/suggest-booking", handler=items.suggest_booking, viewer_may=True),
    ApiRouteDefinition(method="GET", path="/purchases", handler=items.purchases),
  ],
)
