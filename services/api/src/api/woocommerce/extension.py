"""The WooCommerce integration (port of src/extensions/general/woocommerce/index.ts and api-routes.ts).

Connects a company's WooCommerce store via the wc-auth key handshake (or manual key entry) and imports the store's orders and
refunds as rows in the Orders workspace (webshop_orders). Feed-only (same doctrine as the Stripe feed, decision 2026-08-06):
nothing is auto-booked. The user books a row from the Orders page, prefilled against the per-store payment-method mapping and
otherwise BAS 1686 (Fordringar för kontokort och kuponger). Needs WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY, the at-rest key for the
consumer key and secret.

Gateway fees and payouts are still out of scope, but not because they are unreachable: core wc/v3 does not expose them, yet a
WooPayments store also serves /wc/v3/payments/deposits and /payments/reports/transactions (fees, net, deposit_id) under the same
consumer key, given a key whose user has manage_woocommerce. Booking those is a separate settlement-ledger feature.

Served by the /extensions/ext dispatcher at /extensions/ext/woocommerce/<path>: GET /status, POST /connect, /manual-connect and
/verify-store, and the shared sync, backfill, nightly toggle and disconnect (api.transactions.feed_connector_routes). /status is
its own because a company may connect several stores and each carries its skipped-orders list. There is no remote revoke API: the
consumer key lives in the store's wp-admin, so disconnect drops our copy and the panel tells the user to remove the key in
WooCommerce as well."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.accounts.ops import db_message, sqlstate
from api.auth import rate_limit_http
from api.auth.oauth_flow_binding import FLOW_INITIATOR_MISMATCH_MESSAGE, FLOW_INITIATOR_MISMATCH_MESSAGE_EN
from api.auth.rate_limit_http import check_rate_limit
from api.common.invariants.uuid import is_uuid
from api.common.js_json import json_parse
from api.common.zod import js_trim
from api.companies.capabilities import require_capability
from api.companies.entitlement_keys import CAPABILITY
from api.companies.trusted_origin import resolve_request_app_origin
from api.events.types import WoocommerceConnected, WoocommerceDisconnected, event
from api.integrations.types import ApiRouteDefinition, Extension, ExtensionContext
from api.models.webshops import WoocommerceConnection
from api.onboarding import service as onboarding_service
from api.transactions.bank_sync_failure import recover_transaction
from api.transactions.feed_connector_routes import (
  FeedConnectorSpec,
  FeedDisconnectSpec,
  current_connections,
  feed_backfill_route,
  feed_disconnect_route,
  feed_sync_route,
  feed_transaction_sync_route,
  last_disconnected,
)
from api.webshop_orders.booking_lines import DEFAULT_PAYMENT_ACCOUNT
from api.woocommerce import api_client, connect, order_sync
from api.woocommerce.credentials import decrypt_credential, encrypt_credential, is_woocommerce_configured
from api.woocommerce.probe_failure import classify_probe_failure, probe_failure_log_fields, probe_failure_message
from api.woocommerce.repository import WooCommerceRepository
from api.woocommerce.skipped_orders import parse_skipped_orders, skipped_orders_key, skipped_orders_status
from api.woocommerce.types import KEY_SUFFIX_LENGTH, MAX_BACKFILL_YEARS

_RATE_LIMIT_CONNECT = {"max_requests": 10, "window_ms": 60_000}
"""Per user: connect starts an outward-facing handshake."""
_RATE_LIMIT_VERIFY_STORE = {"max_requests": 10, "window_ms": int(connect.HANDSHAKE_TTL.total_seconds() * 1000)}
"""Per user, on proofs of store control, over a whole handshake's lifetime: the key suffix is short, and a bound on tries is what
keeps typing it a proof rather than a guess."""

_PENDING_FRESH = timedelta(minutes=1)
"""A pending row younger than this blocks a second connect attempt so a double-click cannot start two handshake round trips (only
one state would survive, stranding the other at the callback)."""

_NOT_CONFIGURED_MESSAGE = "WooCommerce-integrationen är inte konfigurerad på den här installationen."

type _Copy = dict[str, str]

_INVALID_STORE_URL = {"error": "Ange butikens adress som en giltig https-URL."}
_ALREADY_CONNECTED: _Copy = {
  "error": "Butiken är redan ansluten till ett företag.",
  "error_en": "The store is already connected to a company.",
}
_SUFFIX_MISMATCH: _Copy = {
  "error": "Tecknen stämmer inte med nyckeln. Jämför med nyckeln i butikens WooCommerce-inställningar och försök igen.",
  "error_en": "The characters do not match the key. Compare them with the key in the store's WooCommerce settings and try again.",
}
_SUFFIX_MISMATCH_RESTART: _Copy = {
  "error": "Tecknen stämmer inte med nyckeln. Starta om anslutningen och ta bort den oanvända API-nyckeln i butikens WooCommerce-inställningar.",
  "error_en": "The characters do not match the key. Start the connection again and remove the unused API key in the store's WooCommerce settings.",
}
_TRY_USED: _Copy = {
  "error": "Bekräftelsen för den här anslutningen har redan prövats. Starta om anslutningen och ta bort den oanvända API-nyckeln i butikens WooCommerce-inställningar.",  # noqa: E501
  "error_en": "The confirmation for this connection has already been tried. Start the connection again and remove the unused API key in the store's WooCommerce settings.",  # noqa: E501
}
_NOT_COMPLETED: _Copy = {
  "error": "Kunde inte slutföra anslutningen. Försök igen.",
  "error_en": "Could not complete the connection. Please try again.",
}


async def _sync(session: AsyncSession, connection: dict[str, Any], deadline_ms: float | None) -> Mapping[str, Any]:
  return (await order_sync.sync_woocommerce_orders(session, connection, deadline_ms=deadline_ms)).to_wire()


woocommerce_feed = FeedConnectorSpec(
  extension_id="woocommerce",
  model=WoocommerceConnection,
  capability=CAPABILITY.woocommerce_sync,
  cursor_column="last_order_synced_at",
  max_backfill_years=MAX_BACKFILL_YEARS,
  # Orders book against the payment account, 1686 unless the store maps another.
  settlement_accounts=(DEFAULT_PAYMENT_ACCOUNT,),
  not_connected_message="Ingen ansluten WooCommerce-butik.",
  status_columns=(
    "id",
    "status",
    "store_url",
    "store_name",
    "currency",
    "error_message",
    "connected_at",
    "transaction_sync_enabled",
    "last_order_synced_at",
  ),
  store_column="store_url",
  is_configured=is_woocommerce_configured,
  sync=_sync,
  disconnect=FeedDisconnectSpec(
    columns=("store_url",),
    clear_columns=("oauth_state", "consumer_key_encrypted", "consumer_secret_encrypted"),
    event_type=WoocommerceDisconnected,
    event_identity=lambda connection: {"store_url": connection["store_url"]},
  ),
)


# ── Shared by the routes ─────────────────────────────────────────────────────────────────────────────────────────────


def _company_ctx(ctx: ExtensionContext | None) -> ExtensionContext:
  if ctx is None:
    raise RuntimeError("WooCommerce routes run with a company context")
  return ctx


async def _refusal(ctx: ExtensionContext, prefix: str, limit: Mapping[str, int]) -> Response | None:
  """The gate of every connect route: sandbox users never reach external stores (same doctrine as Stripe connect), the feed is a
  paid capability (woocommerce_sync), the caller's rate limit, and an installation without the encryption key."""
  if ctx.is_anonymous:
    return onboarding_service.sandbox_blocked_response()
  blocked = await onboarding_service.guard_sandbox(ctx.session, UUID(ctx.company_id)) or await require_capability(
    ctx.session, ctx.company_id, CAPABILITY.woocommerce_sync
  )
  if blocked is not None:
    return blocked
  rl = await check_rate_limit(prefix=prefix, identifier=ctx.user_id, max_requests=limit["max_requests"], window_ms=limit["window_ms"])
  if not rl.ok:
    return rl.response
  if not is_woocommerce_configured():
    return JSONResponse({"error": _NOT_CONFIGURED_MESSAGE}, 503)
  return None


async def _json_body(request: Request) -> Any:
  """`await request.json().catch(() => ({}))`; a body that is no object has none of the fields."""
  try:
    body = json_parse(await request.body())
  except ValueError:
    return {}
  return body if body is None or isinstance(body, dict) else {}


async def _connect_body(request: Request) -> dict[str, Any]:
  """The connect routes read their fields straight off the body: JSON `null` still raised there."""
  body = await _json_body(request)
  if body is None:
    raise TypeError("Cannot read properties of null (reading 'store_url')")
  return body


def _store_url_of(body: Mapping[str, Any]) -> str | None:
  store_url = body.get("store_url")
  return api_client.normalize_store_url(store_url) if isinstance(store_url, str) else None


def _trimmed(value: object) -> str:
  return js_trim(value) if isinstance(value, str) else ""


async def _block_or_supersede_existing(ctx: ExtensionContext, repository: WooCommerceRepository, store_url: str) -> Response | None:
  """Existing-connection preflight for both connect paths, scoped to the SAME store: 409 when this store is already actively
  connected or mid-handshake, and supersede stale pendings for it so their oauth_state can never complete a late callback. Other
  stores are untouched: a company may connect several stores."""
  existing = await repository.open_connections(store_url)
  if any(connection["status"] == "active" for connection in existing):
    return JSONResponse({"error": "Butiken är redan ansluten. Koppla från den först om du vill ansluta om den."}, 409)
  if any(datetime.now(UTC) - connection["created_at"] < _PENDING_FRESH for connection in existing):
    return JSONResponse({"error": "En anslutning pågår redan. Vänta och försök igen."}, 409)
  if existing:
    await repository.supersede_pending(store_url)
    # Each write committed on its own in the TS: a superseded attempt stays superseded when what follows fails.
    await ctx.session.commit()
  return None


async def _emit_connected(ctx: ExtensionContext, *, connection_id: str, store_url: str, user_id: str, company_id: str) -> None:
  try:
    await ctx.emit(event(WoocommerceConnected(connection_id=connection_id, store_url=store_url, user_id=user_id, company_id=company_id)))
  except Exception:
    # Audit event failure must not block the connect itself: the row is active.
    await recover_transaction(ctx.session)


# ── GET /status ──────────────────────────────────────────────────────────────────────────────────────────────────────


async def _with_skipped_orders(ctx: ExtensionContext, repository: WooCommerceRepository, connections: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """Attach each store's durable skipped-orders list (skipped_orders.py) to its connection. A failed read is logged and shows no
  list rather than failing the whole status call; the list itself is untouched."""
  keys = [skipped_orders_key(order_sync.woo_store_scope(c["store_url"])) if c["store_url"] else None for c in connections]
  wanted = [key for key in keys if key]
  if not wanted:
    return connections
  read = await repository.skipped_order_values(wanted)
  if read.error is not None:
    ctx.log.warn("[woocommerce] Could not read the skipped-orders list", {"message": db_message(read.error)})
    return connections
  values = {row["key"]: row["value"] for row in read.rows}
  views: list[dict[str, Any]] = []
  for connection, key in zip(connections, keys, strict=True):
    orders = parse_skipped_orders(values.get(key)) if key else []
    views.append({**connection, "skipped_currency_orders": skipped_orders_status(orders)} if orders else connection)
  return views


async def _status(_request: Request, context: ExtensionContext | None) -> Response:
  """Multi-store: per store its active connection, or else its newest pending or failed attempt (so it can be retried or
  removed), and the most recent row when nothing is left and it had connected (so the panel can show a revoked state instead of
  an empty list). `connection` mirrors the first entry for callers of the old single-store shape."""
  ctx = _company_ctx(context)
  repository = WooCommerceRepository(ctx.session, ctx.company_id)
  rows = await repository.connect_attempts(woocommerce_feed.status_columns)
  current = current_connections(rows, lambda row: row["store_url"])
  fallback = last_disconnected(rows)
  listed = current or ([fallback] if fallback else [])
  connections = await _with_skipped_orders(ctx, repository, listed)
  return JSONResponse({"configured": is_woocommerce_configured(), "connection": connections[0] if connections else None, "connections": connections})


# ── POST /connect ────────────────────────────────────────────────────────────────────────────────────────────────────


async def _connect(request: Request, context: ExtensionContext | None) -> Response:
  ctx = _company_ctx(context)
  refused = await _refusal(ctx, "woocommerce:connect", _RATE_LIMIT_CONNECT)
  if refused is not None:
    return refused

  store_url = _store_url_of(await _connect_body(request))
  if not store_url:
    return JSONResponse(_INVALID_STORE_URL, 400)

  repository = WooCommerceRepository(ctx.session, ctx.company_id)
  conflict = await _block_or_supersede_existing(ctx, repository, store_url)
  if conflict is not None:
    return conflict

  # Persist the CSRF state BEFORE handing the user to the store: the callback locates the row by oauth_state alone, so the row
  # must exist before the store can ever POST back with that state.
  oauth_state = uuid4()
  created = await repository.create_pending(user_id=ctx.user_id, store_url=store_url, oauth_state=oauth_state)
  if created.error is not None:
    ctx.log.error(
      "[woocommerce] Failed to stage pending connection",
      {"message": db_message(created.error), "code": sqlstate(created.error), "companyId": ctx.company_id},
    )
    return JSONResponse({"error": "Kunde inte starta anslutningen. Försök igen."}, 500)
  await ctx.session.commit()

  # The browser comes back to the host it started on (brand domain or canonical), validated against the brands table: an
  # unregistered Host header collapses to the canonical origin, as does a failed lookup (a wrong return host costs one bounce; a
  # failed connect start would cost the whole flow).
  app_origin = await resolve_request_app_origin(request, on_lookup_failure="canonical", session=ctx.session)

  ctx.log.info("[woocommerce] Starting wc-auth handshake", {"connection_id": str(created.rows[0]["id"]), "company_id": ctx.company_id})
  return JSONResponse({"url": connect.build_authorize_url(store_url, str(oauth_state), app_origin)})


# ── POST /manual-connect ─────────────────────────────────────────────────────────────────────────────────────────────


async def _manual_connect(request: Request, context: ExtensionContext | None) -> Response:
  ctx = _company_ctx(context)
  refused = await _refusal(ctx, "woocommerce:connect", _RATE_LIMIT_CONNECT)
  if refused is not None:
    return refused

  body = await _connect_body(request)
  store_url = _store_url_of(body)
  consumer_key, consumer_secret = _trimmed(body.get("consumer_key")), _trimmed(body.get("consumer_secret"))
  if not store_url:
    return JSONResponse(_INVALID_STORE_URL, 400)
  if not consumer_key or not consumer_secret:
    return JSONResponse({"error": "Ange både konsumentnyckel och konsumenthemlighet."}, 400)

  repository = WooCommerceRepository(ctx.session, ctx.company_id)
  conflict = await _block_or_supersede_existing(ctx, repository, store_url)
  if conflict is not None:
    return conflict

  # Verify before storing: a typo'd key must fail here, not at 03:45.
  try:
    store_info = await api_client.test_connection_and_fetch_store_info(api_client.WooCredentials(store_url, consumer_key, consumer_secret))
  except Exception as probe_error:
    ctx.log.warn("[woocommerce] Manual credential probe failed", {"companyId": ctx.company_id, **probe_failure_log_fields(probe_error)})
    kind = classify_probe_failure(probe_error)
    copy = probe_failure_message(kind)
    return JSONResponse({"error": copy["sv"], "error_en": copy["en"], "code": f"PROBE_{kind.upper()}"}, 400)

  # The keys were typed in under this user's session: that IS the browser confirmation the activation CHECK requires. The order
  # cursor is seeded with the connection moment, same as the handshake activation (activate_if_complete): older orders are already
  # booked from the bank side, and fetching them is an explicit backfill.
  connected_at = datetime.now(UTC)
  created = await repository.create_active(
    user_id=ctx.user_id,
    store_url=store_url,
    store_name=store_info.name,
    currency=store_info.currency,
    prices_include_tax=store_info.prices_include_tax,
    wc_version=store_info.wc_version,
    consumer_key_encrypted=encrypt_credential(consumer_key),
    consumer_secret_encrypted=encrypt_credential(consumer_secret),
    connected_at=connected_at,
    browser_confirmed_at=connected_at,
    last_order_synced_at=connected_at,
    transaction_sync_enabled=True,
  )
  if created.error is not None:
    code = sqlstate(created.error)
    ctx.log.error("[woocommerce] Failed to create manual connection", {"message": db_message(created.error), "code": code, "companyId": ctx.company_id})
    if code == "23505":
      return JSONResponse({"error": _ALREADY_CONNECTED["error"]}, 409)
    return JSONResponse({"error": "Kunde inte spara anslutningen. Försök igen."}, 500)
  # The insert committed on its own in the TS: a failed event cannot take the connection back.
  await ctx.session.commit()

  connection = created.rows[0]
  await _emit_connected(ctx, connection_id=str(connection["id"]), store_url=connection["store_url"], user_id=ctx.user_id, company_id=ctx.company_id)
  return JSONResponse({"success": True, "connection_id": str(connection["id"])})


# ── POST /verify-store ───────────────────────────────────────────────────────────────────────────────────────────────


async def _park(ctx: ExtensionContext, connection_id: UUID, reason: str) -> None:
  """Close an attempt that will not complete. A park that fails leaves a pending row, which never syncs and which the nightly
  sweep parks."""
  try:
    await connect.park_handshake(ctx.session, connection_id, reason)
  except Exception as error:
    ctx.log.error("[woocommerce] Failed to park a handshake", {"connection_id": str(connection_id), **connect.statement_error(error)})  # noqa: TRY400 - the TS log.error
    return
  await ctx.session.commit()


async def _expired(ctx: ExtensionContext, connection_id: UUID) -> Response:
  await _park(ctx, connection_id, connect.HANDSHAKE_EXPIRED_MESSAGE)
  return JSONResponse({"error": connect.HANDSHAKE_EXPIRED_MESSAGE, "error_en": connect.HANDSHAKE_EXPIRED_MESSAGE_EN, "code": "expired"}, 409)


async def _verify_store(request: Request, context: ExtensionContext | None) -> Response:
  """The last step of the wc-auth connect. wc-auth never says who approved in the store, so the initiator proves control of it:
  the last characters of the key WooCommerce just minted, which only the store's own admin shows (connect.py). Only then does the
  row go live."""
  ctx = _company_ctx(context)
  refused = await _refusal(ctx, "woocommerce:verify-store", _RATE_LIMIT_VERIFY_STORE)
  if refused is not None:
    return refused

  # A JSON null body reads as an empty one: it is a 400, not a crash.
  body = await _json_body(request) or {}
  connection_id, key_suffix = body.get("connection_id"), body.get("key_suffix")
  suffix = connect.normalize_key_suffix(key_suffix) if isinstance(key_suffix, str) else None
  if not isinstance(connection_id, str) or not is_uuid(connection_id) or not suffix:
    return JSONResponse(
      {
        "error": f"Ange de sista {KEY_SUFFIX_LENGTH} tecknen i konsumentnyckeln.",
        "error_en": f"Enter the last {KEY_SUFFIX_LENGTH} characters of the consumer key.",
      },
      400,
    )

  repository = WooCommerceRepository(ctx.session, ctx.company_id)
  found = await repository.pending_connection(connection_id)
  if found.error is not None:
    ctx.log.error(
      "[woocommerce] Could not read the connection to verify",
      {"code": sqlstate(found.error), "message": db_message(found.error), "companyId": ctx.company_id},
    )
    return JSONResponse({"error": "Kunde inte läsa anslutningen. Försök igen.", "error_en": "Could not read the connection. Please try again."}, 500)
  row = found.first
  if row is None:
    return JSONResponse({"error": "Ingen anslutning väntar på bekräftelse.", "error_en": "No connection is waiting for confirmation."}, 404)
  # Activation happens under the session that started the handshake, never a colleague's.
  if str(row["user_id"]) != ctx.user_id:
    return JSONResponse({"error": FLOW_INITIATOR_MISMATCH_MESSAGE, "error_en": FLOW_INITIATOR_MISMATCH_MESSAGE_EN}, 403)

  if connect.is_handshake_expired(row["created_at"]):
    return await _expired(ctx, row["id"])
  if not row["consumer_key_encrypted"]:
    return JSONResponse(
      {
        "error": "Butiken har inte skickat någon nyckel än. Godkänn anslutningen i butiken och försök igen.",
        "error_en": "The store has not sent a key yet. Approve the connection in the store and try again.",
        "code": "not_approved",
      },
      409,
    )
  refused = await _check_suffix(ctx, repository, row, suffix)
  return refused if refused is not None else await _go_live(ctx, repository, row)


async def _check_suffix(ctx: ExtensionContext, repository: WooCommerceRepository, row: Mapping[str, Any], suffix: str) -> Response | None:
  """Tries are bounded. Where the shared rate limiter runs, it bounds them per user over the handshake window. Where none is
  configured (a self-host without one), each approval allows one try: the try claims the handshake's single-use state before the
  comparison, so tries made at once cannot multiply it, and a wrong answer parks the attempt."""
  one_try = not rate_limit_http.is_rate_limiter_configured()
  if one_try:
    claimed = await repository.claim_try(row["id"])
    if claimed.error is not None:
      ctx.log.error(
        "[woocommerce] Failed to claim a store control try",
        {"connection_id": str(row["id"]), "code": sqlstate(claimed.error), "message": db_message(claimed.error)},
      )
      return JSONResponse(_NOT_COMPLETED, 500)
    if not claimed.rows:
      return JSONResponse({**_TRY_USED, "code": "try_used"}, 409)
    await ctx.session.commit()
  if connect.key_suffix_matches(decrypt_credential(row["consumer_key_encrypted"]), suffix):
    return None
  ctx.log.warn("[woocommerce] Store control proof did not match", {"connection_id": str(row["id"]), "companyId": ctx.company_id, "oneTry": one_try})
  if one_try:
    await _park(ctx, row["id"], _SUFFIX_MISMATCH_RESTART["error"])
  return JSONResponse({**(_SUFFIX_MISMATCH_RESTART if one_try else _SUFFIX_MISMATCH), "code": "suffix_mismatch"}, 400)


async def _go_live(ctx: ExtensionContext, repository: WooCommerceRepository, row: Mapping[str, Any]) -> Response:
  """Proven: record the session-bound confirmation the activation CHECK requires, then flip the row."""
  connection_id = str(row["id"])
  confirmed = await repository.confirm_store_control(row["id"])
  if confirmed.error is not None:
    ctx.log.error(
      "[woocommerce] Failed to record the store control proof",
      {"connection_id": connection_id, "code": sqlstate(confirmed.error), "message": db_message(confirmed.error)},
    )
    return JSONResponse(_NOT_COMPLETED, 500)
  await ctx.session.commit()

  activation = await connect.activate_if_complete(ctx.session, row["id"])
  if activation.outcome == "conflict":
    # 23505: the store is already actively connected, to this or another company.
    await _park(ctx, row["id"], _ALREADY_CONNECTED["error"])
    return JSONResponse({**_ALREADY_CONNECTED, "code": "conflict"}, 409)
  if activation.outcome == "incomplete":
    # The window closed between the check above and the flip, or the row left pending meanwhile (a new attempt, a denial):
    # nothing went live.
    if connect.is_handshake_expired(row["created_at"]):
      return await _expired(ctx, row["id"])
    ctx.log.warn("[woocommerce] A proven connection left pending before it went live", {"connection_id": connection_id})
    return JSONResponse(_NOT_COMPLETED, 409)
  if activation.connection is None:
    ctx.log.error("[woocommerce] Failed to activate a proven connection", {"connection_id": connection_id, **(activation.error or {})})
    return JSONResponse(_NOT_COMPLETED, 500)
  await ctx.session.commit()

  live = activation.connection
  await _emit_connected(ctx, connection_id=live["id"], store_url=live["store_url"], user_id=live["user_id"], company_id=live["company_id"])
  return JSONResponse({"success": True, "connection_id": connection_id})


woocommerce_extension = Extension(
  id="woocommerce",
  name="WooCommerce",
  version="1.0.0",
  sector="general",
  api_routes=[
    ApiRouteDefinition(method="GET", path="/status", handler=_status),
    ApiRouteDefinition(method="POST", path="/connect", handler=_connect),
    ApiRouteDefinition(method="POST", path="/manual-connect", handler=_manual_connect),
    ApiRouteDefinition(method="POST", path="/verify-store", handler=_verify_store),
    feed_sync_route(woocommerce_feed),
    feed_backfill_route(woocommerce_feed),
    feed_transaction_sync_route(woocommerce_feed),
    feed_disconnect_route(woocommerce_feed),
  ],
)
