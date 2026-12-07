"""The browser leg of a partner's OAuth code flow (Stripe Connect, Zettle): the one place that turns a pending
connection row into an active one (port of src/lib/auth/partner-oauth-callback.ts).

Each partner route was a physical route with its own copy of this flow, and the copies drifted: Zettle's activation
required the row to still be the pending one it found, Stripe's matched the id alone, so a /connect that superseded
the row between lookup and activation could be revived by the abandoned callback. Here every write is compare-and-set
on the pending row and its oauth_state, so a superseded or already-finished row is never written to.

The order of checks is fixed:
  1. the extension is enabled (a physical route outlives its extension);
  2. a denial or missing parameter ends the flow;
  3. the pending row is found by its single-use oauth_state;
  4. the completion is bound to the initiator's own session, BEFORE the code is burned (a different user is refused,
     an expired session is sent to sign in and the callback re-runs);
  5. the code is burned (oauth_used_codes, OAuth 2.1 4.1.2);
  6. the partner's exchange runs, then the conditional activation.

WooCommerce is not here: wc-auth delivers its keys server to server and the store goes live only after the initiator
proves control of it.

Fortknox: each PostgREST call was its own transaction. Here every statement runs in a savepoint of the request's
transaction, so a refused one (an unknown state, a replayed code, the 23505 of an account already connected) leaves
the later writes possible. The signed-in user is read by the caller (`read_session_user_id`, as
api.auth.oauth_flow_binding takes it).
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from api.auth.oauth_codes import hash_auth_code
from api.auth.oauth_flow_binding import FLOW_INITIATOR_MISMATCH_MESSAGE, require_flow_initiator
from api.common.js_error import database_error_fields
from api.common.whatwg_url import url_origin
from api.events.bus import event_bus
from api.events.types import CoreEvent
from api.integrations.registry import extension_registry

_base_log = structlog.get_logger("partner-oauth-callback")

ACTIVATION_FAILED_MESSAGE = "Anslutningen kunde inte slutföras."


@dataclass(frozen=True, slots=True)
class PartnerOAuthCallback:
  extension_id: str
  """Extension id in the registry, e.g. 'stripe'."""
  display_name: str
  """Display name for the 503 answer, e.g. 'Stripe'."""
  provider: str
  """Log prefix and query-parameter prefix: `<p>_error`, `<p>_connected`."""
  table: str
  """The connections table, with status and oauth_state columns."""
  pending_columns: str
  """Columns the pending lookup selects; must include id, user_id and company_id."""
  return_url: Callable[[Mapping[str, Any] | None], Awaitable[str]]
  """Where the browser goes; the row is the pending row when one was found. Its origin is also where a callback
  reached without a session is sent to sign in, so it must be an allowlisted one (the app or a brand domain)."""
  exchange: Callable[[str, Mapping[str, Any]], Awaitable[dict[str, Any]]]
  """Redeem the code with the partner and return the columns to write on activation (status, oauth_state and
  error_message are set here). Raises on any partner failure; the row is then marked failed."""
  activated_columns: str
  """Columns the activation returns, for the event."""
  conflict_message: str
  """error_message when the account is already actively connected (23505)."""
  connected_event: Callable[[Mapping[str, Any]], CoreEvent]
  """The connected event, built from the activated row."""
  clear_on_failure: Mapping[str, None] | None = None
  """Extra columns cleared when activation fails, e.g. a stored token."""


def _encode_uri_component(value: str) -> str:
  return quote(value, safe="-_.!~*'()")


def _first(request: Request, name: str) -> str | None:
  """URLSearchParams.get: the first value of the parameter, or None."""
  values = request.query_params.getlist(name)
  return values[0] if values else None


def _code_of(error: BaseException) -> str | None:
  fields = database_error_fields(error)
  return fields["code"] if fields else None


def _message_of(error: BaseException) -> str:
  fields = database_error_fields(error)
  return fields["message"] if fields else str(error)


def _set_clause(values: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
  params = {f"v_{i}": value for i, value in enumerate(values.values())}
  clause = ", ".join(f"{column} = :v_{i}" for i, column in enumerate(values))
  return clause, params


async def _update(
  session: AsyncSession, table: str, values: Mapping[str, Any], where: str, where_params: dict[str, Any], returning: str | None = None
) -> Mapping[str, Any] | None:
  clause, params = _set_clause(values)
  sql = f"UPDATE {table} SET {clause} WHERE {where}" + (f" RETURNING {returning}" if returning else "")
  async with session.begin_nested():
    result = await session.execute(text(sql), {**params, **where_params})
    if returning is None:
      return None
    rows = result.mappings().all()
  return dict(rows[0]) if rows else None


async def complete_partner_oauth_callback(
  request: Request,
  session: AsyncSession,
  flow: PartnerOAuthCallback,
  *,
  read_session_user_id: Callable[[], Awaitable[str | None]],
) -> Response:
  log = _base_log.bind(provider=flow.provider)
  if not extension_registry.get(flow.extension_id):
    return JSONResponse({"error": f"{flow.display_name} extension is not enabled", "code": "EXTENSION_DISABLED"}, status_code=503)

  code = _first(request, "code")
  state = _first(request, "state")
  error = _first(request, "error")
  error_description = _first(request, "error_description")

  return_url = await flow.return_url(None)

  def redirect_with(param: str, value: str) -> Response:
    return RedirectResponse(f"{return_url}&{flow.provider}_{param}={_encode_uri_component(value)}", status_code=307)

  if error:
    error_message = error_description or error
    # access_denied is the user cancelling at the partner: an expected outcome.
    log_denied = log.warning if error == "access_denied" else log.error
    log_denied("OAuth authorization denied", error=error, error_description=error_description, has_state=bool(state))

    if state:
      try:
        denied = await _update(
          session,
          flow.table,
          {"status": "error", "error_message": error_message, "oauth_state": None},
          "oauth_state = :state AND status = 'pending'",
          {"state": state},
          returning=flow.pending_columns,
        )
        return_url = await flow.return_url(denied)
      except Exception as cleanup_error:
        log.error("Failed to clean up pending connection:", error=repr(cleanup_error))  # noqa: TRY400 - the TS log.error

    return redirect_with("error", error_message)

  if not code or not state:
    return redirect_with("error", "missing_parameters")

  try:
    # Located by oauth_state alone: a single-use random token written before the redirect and cleared on every
    # outcome below. `.single()`: exactly one row, else an error.
    find_error: dict[str, Any] | None = None
    pending: dict[str, Any] | None = None
    try:
      async with session.begin_nested():
        rows = (
          (await session.execute(text(f"SELECT {flow.pending_columns} FROM {flow.table} WHERE oauth_state = :state AND status = 'pending'"), {"state": state}))
          .mappings()
          .all()
        )
      if len(rows) == 1:
        pending = dict(rows[0])
      else:
        find_error = {"message": "JSON object requested, multiple (or no) rows returned", "code": "PGRST116"}
    except Exception as e:
      find_error = {"message": _message_of(e), "code": _code_of(e)}

    if pending is not None:
      return_url = await flow.return_url(pending)

    if find_error or pending is None:
      log.error("No pending connection for oauth_state", findError=find_error, hasCode=bool(code))
      return redirect_with("error", "invalid_state")

    # The state proves the callback belongs to a flow we started, not WHO is completing it: without this a victim
    # lured into approving someone else's flow would attach their partner account to that someone's company. The
    # partner redirects to the one canonical callback while sessions are per host, so the login bounce goes to the
    # origin of the route's own validated return URL for this row.
    return_origin = url_origin(return_url)
    if return_origin is None:
      raise TypeError("Invalid URL")
    initiator = await require_flow_initiator(
      request,
      str(pending["user_id"]),
      read_session_user_id=read_session_user_id,
      flow=f"{flow.provider}.callback",
      return_origin=return_origin,
    )
    if not initiator.ok:
      if initiator.reason == "no_session":
        # Session expired mid-flow: sign in and the callback re-runs with the same, still unused, code and state.
        assert initiator.response is not None
        return initiator.response
      # A different user completed it: refused without exchanging the code and without marking the row, which stays
      # pending for its initiator.
      return redirect_with("error", FLOW_INITIATOR_MISMATCH_MESSAGE)

    # A code may be exchanged once: the primary key rejects a second insert.
    try:
      async with session.begin_nested():
        await session.execute(text("INSERT INTO oauth_used_codes (code_hash) VALUES (:h)"), {"h": hash_auth_code(code)})
    except Exception as replay_error:
      log.error("Authorization code already used", connectionId=str(pending["id"]), code=_code_of(replay_error))  # noqa: TRY400 - the TS log.error
      return redirect_with("error", "invalid_state")

    activation_fields = await flow.exchange(code, pending)

    # Compare-and-set: the row must still be the pending one carrying this state. A /connect that superseded it
    # between lookup and here clears its oauth_state, and matching the id alone would revive the abandoned flow with
    # the wrong partner account.
    update_error: BaseException | None = None
    activated: Mapping[str, Any] | None = None
    try:
      activated = await _update(
        session,
        flow.table,
        {**activation_fields, "status": "active", "error_message": None, "oauth_state": None},
        "id = :id AND status = 'pending' AND oauth_state = :state",
        {"id": pending["id"], "state": state},
        returning=flow.activated_columns,
      )
    except Exception as e:
      update_error = e

    if update_error is not None:
      # 23505 = one of the partial unique indexes: this partner account is already actively connected (to this or
      # another company), or the company connected in a parallel tab. Both are user-facing conflicts.
      is_conflict = _code_of(update_error) == "23505"
      log.error(
        "Failed to activate connection",
        connectionId=str(pending["id"]),
        error={"message": _message_of(update_error), "code": _code_of(update_error)},
      )
      await _update(
        session,
        flow.table,
        {
          "status": "error",
          "error_message": flow.conflict_message if is_conflict else ACTIVATION_FAILED_MESSAGE,
          "oauth_state": None,
          **(flow.clear_on_failure or {}),
        },
        "id = :id AND status = 'pending'",
        {"id": pending["id"]},
      )
      return redirect_with("error", "account_already_connected" if is_conflict else "activation_failed")

    if activated is None:
      log.error("Pending connection invalidated before activation", connectionId=str(pending["id"]))
      return redirect_with("error", "invalid_state")

    try:
      await event_bus.emit(flow.connected_event(activated), session=session)
    except Exception as emit_error:
      # Non-fatal: the row (the source of truth) is already written.
      log.error("Failed to emit the connected event", connectionId=str(pending["id"]), error=str(emit_error))  # noqa: TRY400 - the TS log.error

    return redirect_with("connected", "true")
  except Exception as caught:
    log.error("Callback error", message=str(caught), name=type(caught).__name__, hasCode=bool(code))  # noqa: TRY400 - the TS log.error

    try:
      await _update(
        session,
        flow.table,
        {"status": "error", "error_message": ACTIVATION_FAILED_MESSAGE, "oauth_state": None},
        "oauth_state = :state AND status = 'pending'",
        {"state": state},
      )
    except Exception as cleanup_error:
      log.error("Callback cleanup failed:", error=repr(cleanup_error))  # noqa: TRY400 - the TS log.error

    return redirect_with("error", "connection_failed")
