"""The session heartbeat handlers, registered on api.users.endpoints.router at /auth/heartbeat.

GET/POST /auth/heartbeat (port of src/app/api/auth/heartbeat/route.ts): the server-authoritative session-timeout
state. GET reports it, POST also records activity. A missing state, one minted for another session, or a pre-toggle
one is (re)initialized as the request gate does; an expired one is a 401 with the reason.
"""

from fastapi import Request
from fastapi.responses import JSONResponse

from api.auth.require_auth import OptionalUserInfo, require_auth
from api.auth.session_timeout import (
  SESSION_AUTH_METHOD_HINT_COOKIE,
  SessionTimeoutReason,
  create_session_timeout_state,
  evaluate_session_timeout,
  fetch_auto_logout_preference,
  get_session_timeout_config,
  is_session_auth_method,
  now_ms,
  session_state_matches_user,
  session_state_needs_remint,
  session_timeout_store,
  sign_session_timeout_state,
  to_session_timeout_client_state,
  verify_session_timeout_state,
)
from api.postgres import DBSession


def _expired(reason: SessionTimeoutReason) -> JSONResponse:
  return JSONResponse(
    {"error": {"code": "SESSION_EXPIRED", "reason": reason}},
    status_code=401,
    headers={"X-Session-Timeout-Reason": reason, "Cache-Control": "no-store"},
  )


async def _heartbeat(request: Request, session: DBSession, info: OptionalUserInfo, *, update_activity: bool) -> JSONResponse:
  auth = await require_auth(session, info)
  if auth.error is not None:
    return auth.error
  assert auth.user is not None and auth.info is not None

  config = get_session_timeout_config()
  now = now_ms()

  if not config.enabled:
    return JSONResponse(
      {
        "data": {
          "enabled": False,
          "idleTimeoutMs": 0,
          "absoluteTimeoutMs": 0,
          "warningMs": 0,
          "serverNow": now,
          "startedAt": now,
          "lastActivityAt": now,
          "method": "password",
        }
      }
    )

  user_id = str(auth.user.id)
  session_id = auth.info.session_id
  state = verify_session_timeout_state(await session_timeout_store.get(user_id, session_id))
  matches = state is not None and session_state_matches_user(state, user_id, session_id)

  if state is None or not matches or session_state_needs_remint(state):
    # A missing, session-mismatched or pre-toggle state is not yet established for this session, not expired.
    hinted = request.cookies.get(SESSION_AUTH_METHOD_HINT_COOKIE)
    auto_logout = await fetch_auto_logout_preference(session, auth.user.id)
    if state is not None and matches:
      fresh = {**state, "autoLogout": bool(auto_logout)}
    else:
      fresh = create_session_timeout_state(
        user_id=user_id,
        session_id=session_id,
        method=hinted if is_session_auth_method(hinted) else "password",  # type: ignore[arg-type]
        auto_logout=bool(auto_logout),
        now=now,
      )
    response = JSONResponse({"data": to_session_timeout_client_state(fresh, config, now)}, headers={"Cache-Control": "no-store"})
    # Unknown preference (failed read): answer without persisting a fail-open snapshot; the next poll retries.
    if auto_logout is not None:
      signed = sign_session_timeout_state(fresh)
      if signed:
        await session_timeout_store.set(user_id, session_id, signed)
    return response

  reason = evaluate_session_timeout(state, config, now)
  if reason:
    return _expired(reason)

  next_state = {**state, "lastActivityAt": now} if update_activity else state
  response = JSONResponse({"data": to_session_timeout_client_state(next_state, config, now)}, headers={"Cache-Control": "no-store"})
  if update_activity:
    signed = sign_session_timeout_state(next_state)
    if signed:
      await session_timeout_store.set(user_id, session_id, signed)
  return response


async def get_heartbeat(request: Request, session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  return await _heartbeat(request, session, info, update_activity=False)


async def post_heartbeat(request: Request, session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  return await _heartbeat(request, session, info, update_activity=True)
