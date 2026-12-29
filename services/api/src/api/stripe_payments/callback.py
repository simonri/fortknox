"""GET /extensions/stripe/callback: the OAuth callback of the Stripe Connect authorization (port of
src/app/api/extensions/stripe/callback/route.ts).

Stripe redirects the browser to the web app's page of this path, which calls this route with the bearer
(oauth_browser_hop). The flow itself (state lookup, initiator binding, code replay guard, compare-and-set activation) is
the shared partner callback."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.auth.oauth_browser_hop import for_caller, session_user_reader
from api.auth.partner_oauth_callback import PartnerOAuthCallback, complete_partner_oauth_callback
from api.auth.require_auth import UnmarkedUserInfo
from api.companies import trusted_origin
from api.events.types import CoreEvent, StripeConnected, event
from api.postgres import DBSession
from api.stripe_payments import connect
from api.stripe_payments.router import router


async def _exchange(code: str, _pending: Mapping[str, Any]) -> dict[str, Any]:
  account = await connect.exchange_code_for_account(code)
  display_name = await connect.fetch_account_display_name(account.stripe_account_id)
  # Seed the balance-transaction cursor with the connection moment. The first sync adds only what was still on the Stripe
  # balance then (money Stripe already paid out is booked from the bank side, #2631), or starts at the connection day when
  # 1686 already carries the balance (crm#1344). Reaching further back is an explicit choice: the feed's backfill.
  connected_at = datetime.now(UTC)
  return {
    "stripe_account_id": account.stripe_account_id,
    "livemode": account.livemode,
    "display_name": display_name,
    "connected_at": connected_at,
    "last_balance_txn_synced_at": connected_at,
    # Feed-only product: connecting Stripe means fetching its transactions, so the nightly feed starts on by default.
    # The panel toggle remains as the opt-out.
    "transaction_sync_enabled": True,
  }


def _connected_event(row: Mapping[str, Any]) -> CoreEvent:
  return event(
    StripeConnected(
      connection_id=str(row["id"]),
      stripe_account_id=row["stripe_account_id"],
      livemode=row["livemode"],
      user_id=str(row["user_id"]),
      company_id=str(row["company_id"]),
    )
  )


def _flow(session: AsyncSession) -> PartnerOAuthCallback:
  async def return_url(row: Mapping[str, Any] | None) -> str:
    # The Stripe surface lives on the import page (?mode=stripe opens the panel directly); the shared flow appends its
    # params with '&'. Stripe redirects to the one registered callback on the canonical host, so the browser goes back to
    # the origin /connect recorded (the app or a brand domain). Re-validated here: the column must never turn this
    # callback into an open redirect.
    stored = row.get("return_origin") if row else None
    return f"{await trusted_origin.resolve_trusted_app_origin(stored, on_lookup_failure='canonical', session=session)}/import?mode=stripe"

  return PartnerOAuthCallback(
    extension_id="stripe",
    display_name="Stripe",
    provider="stripe",
    table="stripe_connections",
    pending_columns="id, user_id, company_id, return_origin",
    return_url=return_url,
    exchange=_exchange,
    activated_columns="id, company_id, user_id, stripe_account_id, livemode",
    conflict_message="Stripe-kontot är redan anslutet till ett företag.",
    connected_event=_connected_event,
  )


@router.get("/extensions/stripe/callback", summary="Finish the Stripe Connect authorization", response_model=None)
async def stripe_callback(request: Request, session: DBSession, info: UnmarkedUserInfo) -> Response:
  response = await complete_partner_oauth_callback(request, session, _flow(session), read_session_user_id=session_user_reader(session, info))
  return for_caller(request, response)
