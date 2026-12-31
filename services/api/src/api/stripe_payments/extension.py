"""The Stripe integration (port of src/extensions/general/stripe/index.ts).

Connects a company's Stripe account via Connect OAuth (Standard accounts). Auto-creates a Stripe Payment Link when an invoice is
sent, and imports the account's balance transactions into the transactions inbox as a bank feed for the Stripe balance (1686).
Feed-only by decision 2026-07-24: nothing is auto-booked. Needs STRIPE_SECRET_KEY (the platform account key, shared with
billing) and STRIPE_CONNECT_CLIENT_ID (ca_... from the platform's Connect settings).

Served by the /extensions/ext dispatcher at /extensions/ext/stripe/<path>: POST /connect and the shared feed routes
(api.transactions.feed_connector_routes: status, sync, backfill, the nightly toggle and disconnect). The OAuth round trip comes
back to api.stripe_payments.callback. The manual sync has the shops' budget (MANUAL_SYNC_BUDGET_MS); the cursor persists per
window and chunk, so the next sync goes on where it stopped."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.accounts.ops import db_message, sqlstate
from api.auth.rate_limit_http import check_rate_limit
from api.common.dates import stockholm_wall_time_to_utc
from api.common.observability.redact import iso_string
from api.companies.capabilities import require_capability
from api.companies.entitlement_keys import CAPABILITY
from api.companies.trusted_origin import resolve_request_app_origin
from api.events.types import StripeDisconnected
from api.integrations.types import ApiRouteDefinition, Extension, ExtensionContext, ExtensionEventHandler, ExtensionLogger
from api.models.webshops import StripeConnection
from api.onboarding import service as onboarding_service
from api.stripe_payments import connect, transaction_sync
from api.stripe_payments.payment_links import create_invoice_payment_link, handle_credit_note_created, handle_invoice_paid
from api.stripe_payments.repository import StripeRepository
from api.stripe_payments.types import MAX_BACKFILL_YEARS
from api.transactions.feed_connector_routes import FeedConnectorSpec, FeedDisconnectSpec, feed_connector_routes

_RATE_LIMIT_CONNECT = {"max_requests": 10, "window_ms": 60_000}
"""Per user: connect is an outward-facing OAuth operation."""

_PENDING_FRESH = timedelta(minutes=1)
"""A pending row younger than this blocks a second connect attempt so a double-click cannot start two OAuth round trips (only one
state would survive, stranding the other at the callback)."""

_NOT_CONFIGURED_MESSAGE = "Stripe-integrationen är inte konfigurerad på den här installationen."


async def _sync(session: AsyncSession, connection: dict[str, Any], deadline_ms: float | None) -> Mapping[str, Any]:
  return (await transaction_sync.sync_stripe_balance_transactions(session, connection, None, deadline_ms)).to_wire()


async def _revoke_remote(connection: dict[str, Any], _log: ExtensionLogger) -> None:
  """Best effort: an already-severed connection raises at Stripe, which is fine (the goal state is reached either way)."""
  if connection["status"] == "active" and isinstance(connection["stripe_account_id"], str):
    await connect.deauthorize_account(connection["stripe_account_id"])


stripe_feed = FeedConnectorSpec(
  extension_id="stripe",
  model=StripeConnection,
  capability=CAPABILITY.stripe_payments,
  cursor_column="last_balance_txn_synced_at",
  max_backfill_years=MAX_BACKFILL_YEARS,
  # Rows are dated on the Swedish day, so the chosen day starts at Swedish midnight (crm#1344).
  backfill_cursor=lambda day: iso_string(stockholm_wall_time_to_utc(day, "00:00")),
  settlement_accounts=(transaction_sync.STRIPE_LEDGER_ACCOUNT,),
  not_connected_message="Inget anslutet Stripe-konto.",
  status_columns=(
    "id",
    "status",
    "stripe_account_id",
    "livemode",
    "display_name",
    "error_message",
    "connected_at",
    "last_event_created_at",
    "transaction_sync_enabled",
    "last_balance_txn_synced_at",
  ),
  is_configured=connect.is_stripe_connect_configured,
  sync=_sync,
  disconnect=FeedDisconnectSpec(
    columns=("stripe_account_id",),
    clear_columns=("oauth_state",),
    event_type=StripeDisconnected,
    event_identity=lambda connection: {"stripe_account_id": connection["stripe_account_id"]},
    revoke_remote=_revoke_remote,
  ),
)


async def _connect(request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    raise RuntimeError("Stripe routes run with a company context")
  # Anonymous and sandbox users must never reach Stripe (same doctrine as billing checkout). The anonymous check is identity
  # truth and runs first (no DB round trip).
  if ctx.is_anonymous:
    return onboarding_service.sandbox_blocked_response()
  blocked = await onboarding_service.guard_sandbox(ctx.session, UUID(ctx.company_id)) or await require_capability(
    ctx.session, ctx.company_id, CAPABILITY.stripe_payments
  )
  if blocked is not None:
    return blocked

  rl = await check_rate_limit(prefix="stripe:connect", identifier=ctx.user_id, **_RATE_LIMIT_CONNECT)
  if not rl.ok:
    assert rl.response is not None
    return rl.response

  if not connect.is_stripe_connect_configured():
    return JSONResponse({"error": _NOT_CONFIGURED_MESSAGE}, 503)

  repository = StripeRepository(ctx.session, ctx.company_id)
  existing = await repository.open_connections()
  if any(connection["status"] == "active" for connection in existing):
    return JSONResponse({"error": "Företaget har redan ett anslutet Stripe-konto. Koppla från det först."}, 409)
  if any(datetime.now(UTC) - connection["created_at"] < _PENDING_FRESH for connection in existing):
    return JSONResponse({"error": "En anslutning pågår redan. Vänta och försök igen."}, 409)
  if existing:
    # Supersede stale pending attempts so their oauth_state can never complete a callback after this new round trip starts.
    await repository.supersede_pending()

  # Persist the CSRF state BEFORE handing the user to Stripe: the callback locates the row by oauth_state alone, so the row must
  # exist before Stripe can ever redirect back with that state.
  oauth_state = uuid4()
  # Remember the allowlisted origin (the app or a brand domain) the flow starts on: Stripe redirects to the one registered
  # callback on the canonical host, where a brand-domain session does not exist.
  return_origin = await resolve_request_app_origin(request, on_lookup_failure="canonical", session=ctx.session)
  livemode = connect.is_live_mode()
  created = await repository.create_pending(user_id=ctx.user_id, oauth_state=oauth_state, livemode=livemode, return_origin=return_origin)
  # Each write committed on its own in the TS: a superseded attempt stays superseded when the insert fails.
  await ctx.session.commit()
  if created.error is not None:
    ctx.log.error(
      "[stripe] Failed to stage pending connection",
      {"message": db_message(created.error), "code": sqlstate(created.error), "companyId": ctx.company_id},
    )
    return JSONResponse({"error": "Kunde inte starta anslutningen. Försök igen."}, 500)

  ctx.log.info(
    "[stripe] Starting Connect OAuth",
    {"connection_id": str(created.rows[0]["id"]), "company_id": ctx.company_id, "livemode": livemode},
  )
  return JSONResponse({"url": connect.build_authorize_url(str(oauth_state))})


stripe_extension = Extension(
  id="stripe",
  name="Stripe-betalningar",
  version="1.0.0",
  # Core-callable services, resolved via the extension registry (core never imports extension code). The send routes use this to
  # auto-fill invoices.payment_link_url before the email/PDF render.
  services={"createInvoicePaymentLink": create_invoice_payment_link},
  event_handlers=[
    # A settled or credited invoice must stop accepting money through its link.
    ExtensionEventHandler(event_type="invoice.paid", handler=handle_invoice_paid),
    ExtensionEventHandler(event_type="credit_note.created", handler=handle_credit_note_created),
  ],
  api_routes=[*feed_connector_routes(stripe_feed), ApiRouteDefinition(method="POST", path="/connect", handler=_connect)],
)
