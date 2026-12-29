"""The Shopify integration (port of src/extensions/general/shopify/index.ts and api-routes.ts).

Connects a company's Shopify store via a merchant-created Dev Dashboard custom app (client credentials grant; the revealable
shpat_ token flow was discontinued 2026-01-01) and upserts the store's paid orders and refunds into webshop_orders (the
Orders page), with per-rate VAT and a line-item snapshot as booking underlag. Feed-only (same doctrine as the WooCommerce
sync): nothing is auto-booked, and Shopify Payments payout/fee reconciliation is out of scope for now (phase 2). Needs
SHOPIFY_CREDENTIALS_ENCRYPTION_KEY, the at-rest key for the client id and secret.

Served by the /extensions/ext dispatcher at /extensions/ext/shopify/<path>: POST /connect, GET /orders/:id/customer
(order_contact_route.py) and the shared feed routes (api.transactions.feed_connector_routes: status, sync, backfill, the
nightly toggle and disconnect). There is no remote revoke API for a merchant-owned custom app: only the merchant can delete
it in their Dev Dashboard, so disconnect drops our copy of the credentials and the panel tells the user to remove the app in
Shopify too."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.auth.rate_limit_http import check_rate_limit
from api.common.js_error import database_error_fields, error_message
from api.common.js_json import json_parse
from api.common.zod import js_trim
from api.companies.capabilities import require_capability
from api.companies.entitlement_keys import CAPABILITY
from api.events.types import ShopifyConnected, ShopifyDisconnected, event
from api.integrations.types import ApiRouteDefinition, Extension, ExtensionContext
from api.models.webshops import ShopifyConnection
from api.shopify import api_client, order_sync
from api.shopify.connect_failure import connect_failure_message, connect_failure_status
from api.shopify.credentials import ShopifyCredentials, encrypt_credential, is_shopify_configured
from api.shopify.guards import NOT_CONFIGURED_MESSAGE, company_ctx, sandbox_refusal
from api.shopify.order_contact_route import shopify_order_contact_route
from api.shopify.repository import ShopifyRepository
from api.shopify.types import MAX_BACKFILL_YEARS
from api.transactions.bank_sync_failure import recover_transaction
from api.transactions.feed_connector_routes import FeedConnectorSpec, FeedDisconnectSpec, feed_connector_routes
from api.webshop_orders.booking_lines import DEFAULT_PAYMENT_ACCOUNT

_RATE_LIMIT_CONNECT = {"max_requests": 10, "window_ms": 60_000}
"""Per user: connect probes the merchant's store."""


async def _sync(session: AsyncSession, connection: dict[str, Any], deadline_ms: float | None) -> Mapping[str, Any]:
  return (await order_sync.sync_shopify_orders(session, connection, deadline_ms=deadline_ms)).to_wire()


shopify_feed = FeedConnectorSpec(
  extension_id="shopify",
  model=ShopifyConnection,
  capability=CAPABILITY.shopify_sync,
  cursor_column="last_order_synced_at",
  max_backfill_years=MAX_BACKFILL_YEARS,
  # Orders book against the payment account, 1686 unless the store maps another.
  settlement_accounts=(DEFAULT_PAYMENT_ACCOUNT,),
  not_connected_message="Ingen ansluten Shopify-butik.",
  status_columns=(
    "id",
    "status",
    "shop_domain",
    "shop_name",
    "currency",
    "error_message",
    "connected_at",
    "transaction_sync_enabled",
    "last_order_synced_at",
  ),
  is_configured=is_shopify_configured,
  sync=_sync,
  disconnect=FeedDisconnectSpec(
    columns=("shop_domain",),
    clear_columns=("client_id_encrypted", "client_secret_encrypted"),
    event_type=ShopifyDisconnected,
    event_identity=lambda connection: {"shop_domain": connection["shop_domain"]},
  ),
)


async def _connect_body(request: Request) -> tuple[str | None, str, str]:
  """(shop domain, client id, client secret) of `await request.json().catch(() => ({}))`. A body of JSON `null` still raised
  on the first property read."""
  try:
    body = json_parse(await request.body())
  except ValueError:
    body = {}
  if body is None:
    raise TypeError("Cannot read properties of null (reading 'shop_domain')")
  fields = body if isinstance(body, dict) else {}
  shop_domain, client_id, client_secret = (fields.get(key) for key in ("shop_domain", "client_id", "client_secret"))
  return (
    api_client.normalize_shop_domain(shop_domain) if isinstance(shop_domain, str) else None,
    js_trim(client_id) if isinstance(client_id, str) else "",
    js_trim(client_secret) if isinstance(client_secret, str) else "",
  )


async def _connect(request: Request, context: ExtensionContext | None) -> Response:
  ctx = company_ctx(context)
  # The feed is a paid capability (shopify_sync).
  blocked = await sandbox_refusal(ctx) or await require_capability(ctx.session, ctx.company_id, CAPABILITY.shopify_sync)
  if blocked is not None:
    return blocked

  rl = await check_rate_limit(prefix="shopify:connect", identifier=ctx.user_id, **_RATE_LIMIT_CONNECT)
  if not rl.ok:
    assert rl.response is not None
    return rl.response

  if not is_shopify_configured():
    return JSONResponse({"error": NOT_CONFIGURED_MESSAGE}, 503)

  shop_domain, client_id, client_secret = await _connect_body(request)
  if not shop_domain:
    return JSONResponse({"error": "Ange butikens myshopify.com-adress, t.ex. minbutik.myshopify.com."}, 400)
  if not client_id or not client_secret:
    return JSONResponse({"error": "Ange både appens klient-ID och klienthemlighet."}, 400)

  repository = ShopifyRepository(ctx.session, ctx.company_id)
  if await repository.active_connection() is not None:
    return JSONResponse({"error": "Företaget har redan en ansluten Shopify-butik. Koppla från den först."}, 409)

  # Verify before storing: a typo'd secret or missing read_orders scope must fail here, not at 03:15, and say which of the
  # two it was.
  try:
    shop_info = await api_client.test_connection_and_fetch_shop_info(ShopifyCredentials(shop_domain, client_id, client_secret))
  except Exception as error:
    cause = {"kind": error.kind, "grantedScopes": error.granted_scopes} if isinstance(error, api_client.ShopifyConnectError) else {}
    ctx.log.warn("[shopify] Credential probe failed", {"companyId": ctx.company_id, "message": error_message(error), **cause})
    # Name what Shopify refused and what to change there (PH 161).
    return JSONResponse({"error": connect_failure_message(error, shop_domain)}, connect_failure_status(error))

  # Seed the order cursor with the connection moment. Orders placed before the merchant connected are already in the books
  # from the bank side, so a first sync that reached further back would only manufacture duplicates (#2631). Reaching further
  # back is an explicit choice: POST /backfill with a start date.
  connected_at = datetime.now(UTC)
  try:
    created = await repository.create_connection(
      user_id=UUID(ctx.user_id),
      shop_domain=shop_domain,
      shop_name=shop_info.name,
      currency=shop_info.currency,
      client_id_encrypted=encrypt_credential(client_id),
      client_secret_encrypted=encrypt_credential(client_secret),
      status="active",
      connected_at=connected_at,
      last_order_synced_at=connected_at,
      transaction_sync_enabled=True,
    )
  except DBAPIError as error:
    fields = database_error_fields(error) or {}
    code = fields.get("code")
    ctx.log.error(  # noqa: TRY400 - the TS log.error
      "[shopify] Failed to create connection",
      {"message": fields.get("message"), "code": code, "companyId": ctx.company_id},
    )
    if code == "23505":
      return JSONResponse({"error": "Butiken är redan ansluten till ett företag."}, 409)
    return JSONResponse({"error": "Kunde inte spara anslutningen. Försök igen."}, 500)
  # The insert committed on its own in the TS: a failed event cannot take the connection back.
  await ctx.session.commit()

  try:
    await ctx.emit(event(ShopifyConnected(connection_id=created["id"], shop_domain=created["shop_domain"], user_id=ctx.user_id, company_id=ctx.company_id)))
  except Exception:
    # Audit event failure must not block the connect itself.
    await recover_transaction(ctx.session)

  return JSONResponse({"success": True, "connection_id": created["id"]})


shopify_extension = Extension(
  id="shopify",
  name="Shopify",
  version="1.0.0",
  sector="general",
  api_routes=[
    ApiRouteDefinition(method="POST", path="/connect", handler=_connect),
    shopify_order_contact_route,
    *feed_connector_routes(shopify_feed),
  ],
)
