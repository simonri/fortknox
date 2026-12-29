"""The Zettle integration (port of src/extensions/general/zettle/index.ts and api-routes.ts).

Connects a company's PayPal Zettle merchant account via partner-hosted OAuth (authorization code grant + rotating refresh token) and
upserts paid purchases and refunds into webshop_orders (the Orders page), with per-rate VAT and a line-item snapshot as booking
underlag. Feed-only (same doctrine as WooCommerce/Shopify): nothing is auto-booked. Finance API payouts/fees are out of scope for v1.
Needs ZETTLE_CLIENT_ID, ZETTLE_CLIENT_SECRET and ZETTLE_CREDENTIALS_ENCRYPTION_KEY.

Served by the /extensions/ext dispatcher at /extensions/ext/zettle/<path>: POST /connect and the shared feed routes
(api.transactions.feed_connector_routes: status, sync, backfill, the nightly toggle and disconnect). Disconnect revokes the app at
Zettle first."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.accounts.ops import db_message, sqlstate
from api.auth.oauth_browser_hop import browser_request
from api.auth.oauth_flows import resolve_oauth_origin
from api.auth.rate_limit_http import check_rate_limit
from api.common.js_error import error_message
from api.companies.capabilities import require_capability
from api.companies.entitlement_keys import CAPABILITY
from api.events.types import ZettleDisconnected
from api.integrations.types import ApiRouteDefinition, Extension, ExtensionContext, ExtensionLogger
from api.models.webshops import ZettleConnection
from api.onboarding import service as onboarding_service
from api.transactions.feed_connector_routes import FeedConnectorSpec, FeedDisconnectSpec, feed_connector_routes
from api.webshop_orders.booking_lines import DEFAULT_PAYMENT_ACCOUNT
from api.zettle import oauth, order_sync
from api.zettle.credentials import is_zettle_configured, refresh_token_of
from api.zettle.repository import ZettleRepository
from api.zettle.types import MAX_BACKFILL_YEARS

_RATE_LIMIT_CONNECT = {"max_requests": 10, "window_ms": 60_000}
_NOT_CONFIGURED_MESSAGE = "Zettle-integrationen är inte konfigurerad på den här installationen."


async def _sync(session: AsyncSession, connection: dict[str, Any], deadline_ms: float | None) -> Mapping[str, Any]:
  return (await order_sync.sync_zettle_purchases(session, connection, deadline_ms=deadline_ms)).to_wire()


async def _revoke_remote(connection: dict[str, Any], _log: ExtensionLogger) -> None:
  if not connection["refresh_token_encrypted"]:
    return
  tokens = await oauth.refresh_access_token(refresh_token_of(connection))
  await oauth.disconnect_application(tokens.access_token)


zettle_feed = FeedConnectorSpec(
  extension_id="zettle",
  model=ZettleConnection,
  capability=CAPABILITY.zettle_sync,
  cursor_column="last_order_synced_at",
  max_backfill_years=MAX_BACKFILL_YEARS,
  # Orders book against the payment account, 1686 unless the store maps another.
  settlement_accounts=(DEFAULT_PAYMENT_ACCOUNT,),
  not_connected_message="Inget anslutet Zettle-konto.",
  status_columns=(
    "id",
    "status",
    "organization_uuid",
    "organization_name",
    "currency",
    "error_message",
    "connected_at",
    "transaction_sync_enabled",
    "last_order_synced_at",
  ),
  is_configured=is_zettle_configured,
  sync=_sync,
  disconnect=FeedDisconnectSpec(
    columns=("organization_uuid", "refresh_token_encrypted"),
    clear_columns=("refresh_token_encrypted", "oauth_state"),
    event_type=ZettleDisconnected,
    event_identity=lambda connection: {"organization_uuid": connection["organization_uuid"]},
    revoke_remote=_revoke_remote,
  ),
)


async def _connect_refusal(ctx: ExtensionContext) -> Response | None:
  if ctx.is_anonymous:
    return onboarding_service.sandbox_blocked_response()
  blocked = await onboarding_service.guard_sandbox(ctx.session, UUID(ctx.company_id))
  return blocked or await require_capability(ctx.session, ctx.company_id, CAPABILITY.zettle_sync)


async def _connect(request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    raise RuntimeError("Zettle routes run with a company context")
  blocked = await _connect_refusal(ctx)
  if blocked is not None:
    return blocked

  rl = await check_rate_limit(prefix="zettle:connect", identifier=ctx.user_id, **_RATE_LIMIT_CONNECT)
  if not rl.ok:
    assert rl.response is not None
    return rl.response

  if not is_zettle_configured():
    return JSONResponse({"error": _NOT_CONFIGURED_MESSAGE}, 503)

  repository = ZettleRepository(ctx.session, ctx.company_id)
  if await repository.has_active_connection():
    return JSONResponse({"error": "Företaget har redan ett anslutet Zettle-konto. Koppla från det först."}, 409)

  # Drop stale pending rows for this company so a retry starts clean.
  await repository.supersede_pending()

  oauth_state = str(uuid4())
  # Remember the validated origin (app or brand domain) the merchant started on: Zettle redirects to the one registered callback URL,
  # so the callback cannot see which brand the browser came from.
  return_origin = await resolve_oauth_origin(browser_request(request))
  created = await repository.create_pending(user_id=ctx.user_id, oauth_state=oauth_state, return_origin=return_origin)
  if created.error is not None:
    ctx.log.error(
      "[zettle] Failed to create pending connection",
      {"message": db_message(created.error), "code": sqlstate(created.error), "companyId": ctx.company_id},
    )
    return JSONResponse({"error": "Kunde inte starta anslutningen. Försök igen."}, 500)

  try:
    return JSONResponse({"url": oauth.build_authorize_url(oauth_state)})
  except Exception as error:
    ctx.log.error("[zettle] Failed to build authorize URL", {"message": error_message(error)})  # noqa: TRY400 - the TS log.error
    return JSONResponse({"error": _NOT_CONFIGURED_MESSAGE}, 503)


zettle_extension = Extension(
  id="zettle",
  name="Zettle",
  version="1.0.0",
  sector="general",
  api_routes=[ApiRouteDefinition(method="POST", path="/connect", handler=_connect), *feed_connector_routes(zettle_feed)],
)
