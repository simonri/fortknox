"""GET /orders/:id/customer: the billing name, company and email of one synced Shopify order, fetched from the store when the
user opens Skapa faktura on it (port of src/extensions/general/shopify/lib/order-contact-route.ts).

The answer prefills the customer the invoice is created for; nothing is written here, so the order row keeps carrying no
names (crm#1032) and the contact lands only on the customer the user confirms. Write access is required because the data only
serves creating an invoice. Never logs the contact itself."""

from dataclasses import asdict

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.auth.rate_limit_http import check_rate_limit
from api.common.invariants.uuid import is_uuid
from api.common.js_error import error_message
from api.companies.capabilities import require_capability
from api.companies.entitlement_keys import CAPABILITY
from api.integrations.types import ApiRouteDefinition, ExtensionContext
from api.shopify import api_client
from api.shopify.credentials import credentials_of, is_shopify_configured
from api.shopify.guards import NOT_CONFIGURED_MESSAGE, company_ctx, sandbox_refusal
from api.shopify.repository import ShopifyRepository

_RATE_LIMIT_ORDER_CONTACT = {"max_requests": 30, "window_ms": 60_000}
"""Per user: every call reaches the merchant's store."""


async def _order_contact(request: Request, context: ExtensionContext | None) -> Response:
  ctx = company_ctx(context)
  # Sandbox sessions and companies never reach an external store.
  blocked = await sandbox_refusal(ctx) or await require_capability(ctx.session, ctx.company_id, CAPABILITY.shopify_sync)
  if blocked is not None:
    return blocked

  rl = await check_rate_limit(prefix="shopify:order-contact", identifier=ctx.user_id, **_RATE_LIMIT_ORDER_CONTACT)
  if not rl.ok:
    assert rl.response is not None
    return rl.response

  order_id = next(iter(request.query_params.getlist("_id")), "")
  if not is_uuid(order_id):
    return JSONResponse({"error": "Ogiltigt order-id."}, 400)

  repository = ShopifyRepository(ctx.session, ctx.company_id)
  order = await repository.order(order_id)
  if order is None or order["platform"] != "shopify" or order["row_type"] != "order":
    return JSONResponse({"error": "Ordern hittades inte."}, 404)

  if not is_shopify_configured():
    return JSONResponse({"error": NOT_CONFIGURED_MESSAGE}, 503)

  # The order's store scope is the store's myshopify.com domain.
  connection = await repository.active_connection(order["store_scope"])
  if connection is None:
    return JSONResponse({"error": "Ingen ansluten Shopify-butik."}, 404)

  try:
    session = await api_client.create_shopify_session(credentials_of(connection))
    contact = await api_client.fetch_order_contact(session, order["platform_order_id"])
  except Exception as error:
    ctx.log.warn("[shopify] Order contact lookup failed", {"companyId": ctx.company_id, "message": error_message(error)})
    return JSONResponse({"error": "Kunde inte hämta kunduppgifterna från Shopify. Försök igen."}, 502)
  if contact is None:
    return JSONResponse({"error": "Ordern finns inte längre i Shopify."}, 404)
  return JSONResponse(asdict(contact))


shopify_order_contact_route = ApiRouteDefinition(method="GET", path="/orders/:id/customer", handler=_order_contact, require_write=True)
