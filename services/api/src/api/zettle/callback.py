"""GET /extensions/zettle/callback: the OAuth callback of the Zettle partner authorization (port of
src/app/api/extensions/zettle/callback/route.ts).

Zettle redirects the browser to the web app's page of this path, which calls this route with the bearer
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
from api.events.types import CoreEvent, ZettleConnected, event
from api.postgres import DBSession
from api.settings import settings
from api.zettle import credentials, oauth
from api.zettle.return_origin import validate_return_origin
from api.zettle.router import router


async def _exchange(code: str, _pending: Mapping[str, Any]) -> dict[str, Any]:
  tokens = await oauth.exchange_code_for_tokens(code)
  user_self = await oauth.fetch_user_self(tokens.access_token)
  # Seed the purchase cursor with the connection moment. Sales made before the merchant connected are already in the books
  # from the bank side, so a first sync that reached further back would only manufacture duplicates. Reaching further back
  # is an explicit choice: the feed's backfill with a start date.
  connected_at = datetime.now(UTC)
  return {
    "organization_uuid": user_self.organization_uuid,
    "organization_name": None,
    "refresh_token_encrypted": credentials.encrypt_credential(tokens.refresh_token),
    "connected_at": connected_at,
    "last_order_synced_at": connected_at,
    "transaction_sync_enabled": True,
  }


def _connected_event(row: Mapping[str, Any]) -> CoreEvent:
  return event(
    ZettleConnected(connection_id=str(row["id"]), organization_uuid=row["organization_uuid"], user_id=str(row["user_id"]), company_id=str(row["company_id"]))
  )


def _flow(session: AsyncSession) -> PartnerOAuthCallback:
  app_base = (settings.FRONTEND_BASE_URL or "http://localhost:3000").removesuffix("/")

  async def return_url(row: Mapping[str, Any] | None) -> str:
    # Return the browser to the origin the connect flow started on. Zettle redirects to the one registered callback URL,
    # so a white-label user would otherwise land on the canonical app domain. The stored value is re-validated: the app
    # origin or a brand domain, never an arbitrary URL.
    return f"{await validate_return_origin(row.get('return_origin') if row else None, app_base, session=session)}/import?mode=zettle"

  return PartnerOAuthCallback(
    extension_id="zettle",
    display_name="Zettle",
    provider="zettle",
    table="zettle_connections",
    pending_columns="id, user_id, company_id, return_origin",
    return_url=return_url,
    exchange=_exchange,
    activated_columns="id, company_id, user_id, organization_uuid",
    conflict_message="Zettle-organisationen är redan ansluten till ett företag.",
    connected_event=_connected_event,
    clear_on_failure={"refresh_token_encrypted": None},
  )


@router.get("/extensions/zettle/callback", summary="Finish the Zettle authorization", response_model=None)
async def zettle_callback(request: Request, session: DBSession, info: UnmarkedUserInfo) -> Response:
  response = await complete_partner_oauth_callback(request, session, _flow(session), read_session_user_id=session_user_reader(session, info))
  return for_caller(request, response)
