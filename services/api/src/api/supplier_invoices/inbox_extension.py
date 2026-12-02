"""The invoice inbox (Dokumentinkorg): the integration's API routes and its document.classified handler (port of
src/extensions/general/invoice-inbox/index.ts, purchasing.api.02; the former extension is part of the purchasing
module, enabled per deployment through api.integrations, PLAN 4.8).

Served by the /extensions/ext dispatcher at /extensions/ext/invoice-inbox/<path>. The handlers live by group:
api.supplier_invoices.inbox_upload_routes (manual and signed uploads, attach, retry), inbox_item_routes (the item
workqueue, booking, purchases, received-mail history), inbox_address_routes (the shared address and the custom
domains) and inbox_inbound_route (the inbound mail webhook).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

from api.auth.service import require_write_permission
from api.common.js_error import error_message
from api.integrations.types import ApiRouteDefinition, Extension, ExtensionContext, ExtensionEventHandler
from api.supplier_invoices import inbox_address_routes as addresses
from api.supplier_invoices import inbox_inbound_route as inbound_route
from api.supplier_invoices import inbox_item_routes as items
from api.supplier_invoices import inbox_upload_routes as uploads
from api.supplier_invoices.inbox_common import extension_log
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


def _writer(handler: Any) -> Any:
  """invoice_inbox_items' INSERT/UPDATE/DELETE policies (current_user_can_write()): Accounted's handlers ran under RLS,
  so a viewer's write touched no row. The dispatcher has no write gate, and invoice_inbox_items has no writer-role
  trigger, so the item-writing routes refuse a viewer here, with the 403 every require_write route answers."""

  async def gated(request: Request, ctx: ExtensionContext | None) -> Response:
    if ctx is not None:
      check = await require_write_permission(ctx.session, UUID(ctx.user_id), company_id=UUID(ctx.company_id))
      if not check.ok and check.response is not None:
        return check.response
    return await handler(request, ctx)  # type: ignore[no-any-return]

  return gated


async def handle_document_classified(payload: Any, ctx: ExtensionContext | None) -> None:
  """Arkiv said what a document is: queue a receipt or invoice that came in another way, release what is not booked
  from here, and carry a person's type onto the item already queued."""
  document_id = str(payload.document.id)
  try:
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
    if outcome in ("queued", "requeued", "retyped", "routed_to_arkiv"):
      extension_log.info("routed classified document", {"doc": document_id, "docType": payload.doc_type, "outcome": outcome})
  except Exception as err:
    extension_log.warn("routing classified document failed", {"doc": document_id, "reason": error_message(err)})


invoice_inbox_extension = Extension(
  id="invoice-inbox",
  name="Dokumentinkorg",
  version="3.0.0",
  event_handlers=[ExtensionEventHandler(event_type="document.classified", handler=handle_document_classified)],
  api_routes=[
    ApiRouteDefinition(method="POST", path="/upload", handler=uploads.upload),
    ApiRouteDefinition(method="POST", path="/upload/create", handler=uploads.upload_create),
    ApiRouteDefinition(method="POST", path="/upload/complete", handler=uploads.upload_complete),
    ApiRouteDefinition(method="GET", path="/items", handler=items.list_items),
    ApiRouteDefinition(method="GET", path="/items/:id/history", handler=items.item_history),
    ApiRouteDefinition(method="GET", path="/items/:id/credit-target", handler=items.item_credit_target),
    ApiRouteDefinition(method="GET", path="/items/:id", handler=items.get_item),
    ApiRouteDefinition(method="PATCH", path="/items/:id/fields", handler=_writer(items.update_item_fields)),
    ApiRouteDefinition(method="PUT", path="/items/:id/extracted-data", handler=_writer(items.replace_extracted_data)),
    ApiRouteDefinition(method="POST", path="/items/:id/attach-document", handler=uploads.attach_document),
    ApiRouteDefinition(method="POST", path="/items/:id/match-supplier", handler=_writer(items.match_supplier)),
    ApiRouteDefinition(method="POST", path="/items/:id/match-transaction", handler=_writer(items.match_transaction)),
    ApiRouteDefinition(method="POST", path="/items/:id/unmatch-transaction", handler=_writer(items.unmatch_transaction)),
    ApiRouteDefinition(method="GET", path="/transaction-candidates", handler=items.transaction_candidates),
    ApiRouteDefinition(method="POST", path="/items/:id/retry-extraction", handler=_writer(uploads.retry_extraction)),
    ApiRouteDefinition(method="GET", path="/inbox/address", handler=addresses.inbox_address),
    ApiRouteDefinition(method="POST", path="/inbox/rotate", handler=addresses.rotate_inbox),
    ApiRouteDefinition(method="GET", path="/inbox/domain", handler=addresses.get_domain),
    ApiRouteDefinition(method="POST", path="/inbox/domain", handler=addresses.claim_domain),
    ApiRouteDefinition(method="POST", path="/inbox/domain/verify", handler=addresses.verify_domain),
    ApiRouteDefinition(method="DELETE", path="/inbox/domain", handler=addresses.remove_domain),
    ApiRouteDefinition(method="POST", path="/inbound", handler=inbound_route.inbound, skip_auth=True),
    ApiRouteDefinition(method="GET", path="/inbound-history", handler=items.inbound_history),
    ApiRouteDefinition(method="DELETE", path="/items/:id", handler=_writer(items.delete_item)),
    ApiRouteDefinition(method="POST", path="/items/:id/convert", handler=_writer(items.convert_item)),
    ApiRouteDefinition(method="POST", path="/items/:id/book-direct", handler=_writer(items.book_direct)),
    ApiRouteDefinition(method="POST", path="/items/bulk-book", handler=_writer(items.bulk_book)),
    # Computes a proposal from reads only; nothing is written.
    ApiRouteDefinition(method="POST", path="/items/:id/suggest-booking", handler=items.suggest_booking, viewer_may=True),
    ApiRouteDefinition(method="GET", path="/purchases", handler=items.purchases),
  ],
)
