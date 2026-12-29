"""GET /extensions/woocommerce/return: the browser leg of the wc-auth handshake (port of
src/app/api/extensions/woocommerce/return/route.ts). WooCommerce redirects the merchant to the web app's page of this
path with ?success=1|0&user_id=<our oauth_state>, after it has posted the keys to the callback; the page calls this route
with the bearer (oauth_browser_hop).

This leg activates nothing. The redirect carries only the success flag and our own state, both of which the initiator
already holds in the authorize URL, so it cannot tell whether the store's own admin approved. On success it sends the
initiator to the panel, where the store goes live once they prove control of it. It still closes what it can: a denial, a
return completed by a different signed-in user (refused, keys taken back) and a handshake past its TTL."""

from collections.abc import Awaitable, Callable

import structlog
from fastapi import Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse, RedirectResponse, Response

from api.auth.oauth_browser_hop import browser_request, for_caller, session_user_reader
from api.auth.oauth_flow_binding import FLOW_INITIATOR_MISMATCH_MESSAGE, require_flow_initiator
from api.auth.require_auth import UnmarkedUserInfo
from api.common.invariants.uuid import is_uuid
from api.companies import trusted_origin
from api.integrations.registry import extension_registry
from api.postgres import DBSession
from api.woocommerce import connect
from api.woocommerce.router import router

log = structlog.get_logger("woocommerce/return")


def _redirect(url: str) -> Response:
  return RedirectResponse(url, status_code=307)


@router.get("/extensions/woocommerce/return", summary="Finish the browser leg of the WooCommerce handshake", response_model=None)
async def woocommerce_return(request: Request, session: DBSession, info: UnmarkedUserInfo) -> Response:
  if not extension_registry.get("woocommerce"):
    return JSONResponse({"error": "WooCommerce extension is not enabled", "code": "EXTENSION_DISABLED"}, status_code=503)

  success = request.query_params.get("success")
  state = request.query_params.get("user_id")
  hop = browser_request(request)

  # The store redirected the browser to the origin the connect started on (build_authorize_url), where the session lives.
  # Send the panel redirect to that same host, validated against the brands table; an unknown host or a failed lookup
  # collapses to the canonical app URL. The base already has a query, so appended params below use '&'.
  base_url = await trusted_origin.resolve_request_app_origin(hop, on_lookup_failure="canonical", session=session)
  return_url = f"{base_url}/import?mode=woocommerce"

  if success == "1":
    return for_caller(request, await _complete_approved(hop, session, state, return_url, session_user_reader(session, info)))

  # Denied (or malformed): close out the pending row so its state can never complete a late callback, then surface the
  # denial to the panel.
  if state:
    try:
      await connect.close_handshake(session, "Anslutningen nekades i butiken.", state=state)
    except Exception as cleanup_error:
      log.error("failed to clean up denied connection", message=connect.statement_error(cleanup_error)["message"])  # noqa: TRY400 - the TS log.error
  return for_caller(request, _redirect(f"{return_url}&woocommerce_error=denied"))


async def _complete_approved(
  request: Request, session: AsyncSession, state: str | None, return_url: str, read_session_user_id: Callable[[], Awaitable[str | None]]
) -> Response:
  """The approved leg: find the row this state belongs to, require that the browser completing it is the initiator's, then
  hand them to the panel for the proof of store control."""
  connected_url = f"{return_url}&woocommerce_connected=true"
  if not state or not is_uuid(state):
    # Nothing to bind against. The panel polls /status for the truth, and no row is finalized by this route on its own.
    return _redirect(connected_url)

  rows = (
    (
      await session.execute(
        text("""
          SELECT id, user_id, status, created_at FROM woocommerce_connections
          WHERE oauth_state = CAST(CAST(:state AS text) AS uuid) AND status IN ('pending', 'active')
        """),
        {"state": state},
      )
    )
    .mappings()
    .all()
  )
  if len(rows) != 1:
    # Already consumed (a re-visit of the return URL), superseded, or unknown: there is nothing left to bind.
    return _redirect(connected_url)
  row = rows[0]
  connection_id = str(row["id"])

  initiator = await require_flow_initiator(request, str(row["user_id"]), read_session_user_id=read_session_user_id, flow="woocommerce.return")
  if not initiator.ok:
    if initiator.reason == "no_session":
      # Session expired mid-handshake: sign in and this route re-runs with the same state. The row is untouched.
      assert initiator.response is not None
      return initiator.response
    # A different user completed it. The callback POST may already have staged the store's keys, so refusing means taking
    # that back: keys wiped, state consumed, row parked in 'error' with the reason, so the late callback finds nothing to
    # stage against either. Rows activated by the pre-gate callback are revoked the same way.
    try:
      await connect.close_handshake(session, FLOW_INITIATOR_MISMATCH_MESSAGE, connection_id=connection_id, statuses=("pending", "active"))
    except Exception as revoke_error:
      log.error("failed to revoke connection completed by a non-initiator", connectionId=connection_id, **connect.statement_error(revoke_error))  # noqa: TRY400 - the TS log.error
    return _redirect(f"{return_url}&woocommerce_error=wrong_user")

  # Initiator confirmed. A row the pre-gate callback already activated has been fully handed over: consume the state so
  # the token cannot be presented again.
  if row["status"] == "active":
    try:
      async with session.begin_nested():
        await session.execute(text("UPDATE woocommerce_connections SET oauth_state = NULL WHERE id = :id AND status = 'active'"), {"id": row["id"]})
    except Exception as consume_error:
      log.warning("failed to consume oauth_state after handover", connectionId=connection_id, **connect.statement_error(consume_error))
    return _redirect(connected_url)

  if connect.is_handshake_expired(row["created_at"]):
    await connect.park_handshake(session, connection_id, connect.HANDSHAKE_EXPIRED_MESSAGE)
    return _redirect(f"{return_url}&woocommerce_error=expired")

  # Approved in the store, which proves nothing about who approved. No "connected" toast: the panel asks the initiator for
  # the proof of store control, and the store goes live only when it matches. The row and its state are left as they are.
  return _redirect(return_url)
