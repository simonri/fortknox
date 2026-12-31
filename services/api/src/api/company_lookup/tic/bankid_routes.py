# ruff: noqa: TRY400 (failures are logged with their message as the TS did: a stack trace can carry the session)
"""BankID login, signup and linking through TIC Identity (the /bankid/* routes of src/extensions/general/tic/index.ts).

The TIC session id never reaches the browser: it lives in the signed flow cookie (bankid_flow_cookie), and every terminal outcome clears it.
/start, /poll, /complete and /cancel are public, since the person has no session yet; /link and /unlink act on the signed-in user.

Accounted's writes were autocommitted. Here the claim of a BankID session is committed before anything is minted or mailed for it, so a
request that fails later cannot hand the session out a second time."""

import hashlib
import re
import time
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.accounts.ops import db_message, sqlstate
from api.auth.bankid import encrypt_personal_number, hash_personal_number
from api.auth.brand_signup_gate import evaluate_brand_signup_gate, read_invite_token_from_cookie_header
from api.auth.callback import reconcile_pending_bankid_identity
from api.auth.identity import IdentityError, IdentityUser, identity_provider
from api.auth.require_auth import AuthResult, require_auth
from api.common.ip import request_client_ip
from api.common.logger import create_logger
from api.common.route_context import request_user
from api.common.zod import js_trim
from api.company_lookup.tic import bankid_client
from api.company_lookup.tic.bankid_confirmation_mail import send_bankid_signup_confirmation
from api.company_lookup.tic.bankid_flow_cookie import (
  BANKID_FLOW_ID_HEADER,
  FLOW_VERIFIED_WINDOW_SECONDS,
  FLOW_WINDOW_SECONDS,
  BankIdFlowResult,
  BankIdFlowState,
  clear_bankid_flow_cookies,
  is_bankid_flow_mode,
  now_ms,
  read_bankid_flow,
  set_bankid_flow_cookies,
)
from api.company_lookup.tic.bankid_flow_result import open_bankid_result, seal_bankid_result
from api.company_lookup.tic.bankid_pending import has_foreign_credential, is_unadopted_pending_account, revoke_pending_identity
from api.company_lookup.tic.bankid_types import BankIdPollResponse, BankIdUser
from api.company_lookup.tic.enrichment import fetch_and_store_enrichment
from api.company_lookup.tic.repository import BankIdRepository
from api.company_lookup.tic.session_exchange import bankid_session_exchange
from api.company_lookup.tic.tic_types import TICAPIError
from api.integrations.types import ExtensionContext
from api.users.service import user_service
from api.workspace.legal import record_signup_acceptances

log = create_logger("tic/bankid")

_SIGNUP_FAILED = {"error": "internal_error", "message": "Kunde inte skapa kontot. Försök igen."}
_SESSION_INVALID = {"error": "session_invalid", "message": "BankID-sessionen är inte längre giltig. Försök igen."}
_LINK_SESSION_INVALID = {"error": "session_invalid", "message": "BankID session is not complete"}
_NO_SESSION = {"error": "no_session"}
_NOT_RESPONDING = {"error": "service_unavailable", "message": "BankID service is not responding"}
_UNAVAILABLE = {"error": "service_unavailable", "message": "BankID service is temporarily unavailable"}

_NO_SUCH_ORDER = re.compile("no such order", re.IGNORECASE)

# Per-IP rate limit for /bankid/start: each call is a billable TIC session.
BANKID_START_COOLDOWN_SECONDS = 5.0
_START_COOLDOWNS_MAX = 10_000
_start_cooldowns: dict[str, float] = {}


def _session(request: Request) -> AsyncSession:
  return request.state.async_session


async def _authenticated(request: Request) -> AuthResult:
  return await require_auth(_session(request), await request_user(request))


async def _body(request: Request) -> dict[str, Any]:
  """The JSON body, {} when it is missing, malformed or no object."""
  try:
    body = await request.json()
  except Exception:
    return {}
  return body if isinstance(body, dict) else {}


def _forwarded_host(request: Request) -> str:
  """The host the browser is on, as the proxy forwarded it. '' when unknown."""
  forwarded = request.headers.get("x-forwarded-host")
  return forwarded if forwarded is not None else request.headers.get("host") or ""


def _settled(response: Response) -> Response:
  """End the flow with this answer: a session is usable once."""
  clear_bankid_flow_cookies(response)
  return response


def _refused(route: Literal["complete", "link"], reason: str, flow: BankIdFlowState | None = None, **fields: Any) -> Response:
  log.warn(f"{route} refused", {"reason": reason, **fields, **({"session": flow.session_id[:8]} if flow else {})})
  return JSONResponse(_SESSION_INVALID if route == "complete" else _LINK_SESSION_INVALID, 400)


async def _consume_session(session: AsyncSession, session_id: str) -> bool:
  """Claim a BankID session, atomically and exactly once; False when it was already spent.

  Every tab of a browser shares the flow cookie, so two of them can see `complete` in the same poll tick, and clearing the cookie stops
  neither request that already carries it. The primary key does. Any other failure fails closed: minting a second login is worse than
  asking the person to identify themselves again."""
  claim = await BankIdRepository(session).claim_session(session_id)
  if claim.error is None:
    await session.commit()
    return True
  if sqlstate(claim.error) != "23505":
    log.error("could not claim bankid session; refusing to complete", {"code": sqlstate(claim.error), "message": db_message(claim.error)})
  return False


def _seal_if_possible(user: BankIdUser | None) -> BankIdFlowResult | None:
  """The seal for the cookie, or None when there is no user on the poll answer or no BANKID_ENCRYPTION_KEY here: the routes then ask TIC to
  collect, as they did before the seal."""
  if not user or not user.get("personalNumber"):
    return None
  try:
    return seal_bankid_result(user)
  except Exception as error:
    log.warn("poll: could not seal the identification, falling back to collect", {"message": str(error)})
    return None


async def _completed_user(flow: BankIdFlowState, route: Literal["complete", "link"]) -> BankIdUser | None:
  """The identification a flow completed with: sealed in the cookie by /poll, else collected from TIC (a flow whose completing poll answer
  never reached the browser). None when neither has it; TIC hands a completed result out at most twice, so there is nothing left to retry
  (#2471)."""
  sealed = open_bankid_result(flow)
  if sealed:
    return sealed
  collected = await bankid_client.collect_bankid_result(flow.session_id)
  user = collected.get("user")
  if collected.get("status") == "complete" and user:
    return user
  log.warn(f"{route} refused: no completed identification", {"reason": "not_complete", "ticStatus": collected.get("status"), "session": flow.session_id[:8]})
  return None


# ── /bankid/start ──────────────────────────────────────────────────────────────────────────────────────────────────


def _take_start_slot(ip: str) -> bool:
  now = time.monotonic()
  last = _start_cooldowns.get(ip)
  if last is not None and now - last < BANKID_START_COOLDOWN_SECONDS:
    return False
  _start_cooldowns[ip] = now
  if len(_start_cooldowns) > _START_COOLDOWNS_MAX:
    for key in [key for key, at in _start_cooldowns.items() if now - at > BANKID_START_COOLDOWN_SECONDS]:
      del _start_cooldowns[key]
  return True


async def start(request: Request, _ctx: ExtensionContext | None) -> Response:
  try:
    ip = request_client_ip(request.headers) or "127.0.0.1"

    # The flow a session is opened for is fixed here and read back at /complete. Checked before the rate limit: a malformed request starts
    # no billable session, so it does not spend the caller's cooldown.
    mode = (await _body(request)).get("mode")
    if not is_bankid_flow_mode(mode):
      return JSONResponse({"error": "mode is required"}, 400)

    # A link flow is owned by the user who opened it (BankIdFlowState.user_id).
    user_id: str | None = None
    if mode == "link":
      auth = await _authenticated(request)
      if auth.error is not None or auth.user is None:
        return auth.error or JSONResponse({"error": "Unauthorized"}, 401)
      user_id = str(auth.user.id)

    if not _take_start_slot(ip):
      return JSONResponse({"error": "Too many requests"}, 429)

    started = await bankid_client.start_bankid_auth(ip, request.headers.get("user-agent") or None)
    flow_id = str(uuid4())
    # The session id is left out: a bearer credential for the holder's personnummer and for a login.
    tokens = {key: started[key] for key in ("autoStartToken", "qrStartToken", "qrStartSecret") if key in started}
    response = JSONResponse({"data": {"flowId": flow_id, **tokens}})
    now = now_ms()
    set_bankid_flow_cookies(
      response,
      BankIdFlowState(
        session_id=started["sessionId"], flow_id=flow_id, mode=mode, user_id=user_id, started_at=now, expires_at=now + FLOW_WINDOW_SECONDS * 1000
      ),
    )
    return response
  except TICAPIError as error:
    if error.code == "NOT_CONFIGURED":
      return JSONResponse({"error": "not_configured", "message": "BankID is not configured"}, 503)
    if error.code == "RATE_LIMIT_EXCEEDED":
      return JSONResponse({"error": "rate_limit", "message": "Rate limit exceeded"}, 429)
    if error.code == "TIMEOUT":
      log.error("start timed out: TIC Identity API unreachable", {"statusCode": error.status_code})
      return JSONResponse(_NOT_RESPONDING, 503)
    log.error("start failed: TIC API error", {"statusCode": error.status_code, "code": error.code, "message": error.message})
    return JSONResponse(_UNAVAILABLE, 502)
  except Exception as error:
    log.error("start failed: unexpected error", error)
    return JSONResponse({"error": "internal_error", "message": "Failed to start BankID session"}, 500)


# ── /bankid/poll ───────────────────────────────────────────────────────────────────────────────────────────────────


def _is_gone(error: TICAPIError) -> bool:
  """TIC no longer knows the session (404), answered 410 for an expired one, or a 4xx "No such order" for an order BankID expired."""
  status = error.status_code
  return status in (404, 410) or (status is not None and 400 <= status < 500 and _NO_SUCH_ORDER.search(error.message) is not None)


async def _poll_tic(flow: BankIdFlowState) -> BankIdPollResponse | None:
  """TIC's answer for a flow with nothing sealed, or None when the session is over.

  The cookie is not cleared for a dead session: a clearing Set-Cookie cannot be aimed at one flow, so a slow answer about it would delete
  whatever flow is in the jar by the time it lands. The stale cookie is harmless and expires on its own."""
  try:
    result = await bankid_client.poll_bankid_session(flow.session_id)
  except TICAPIError as error:
    if not _is_gone(error):
      raise
    log.info("poll no_session", {"reason": "tic_gone", "statusCode": error.status_code, "session": flow.session_id[:8]})
    return None
  # An expired session's 410 body has no `status` at all.
  if not result or not result.get("status"):
    log.info("poll no_session", {"reason": "no_status", "session": flow.session_id[:8]})
    return None
  if result["status"] != "pending":
    has_user = bool((result.get("user") or {}).get("personalNumber"))
    log.info("poll status", {"status": result["status"], "hintCode": result.get("hintCode"), "hasUser": has_user, "source": "tic"})
  if result["status"] == "collected":
    # Terminal, so the tab settles instead of polling to its deadline. The panel shows the message as it is.
    log.warn("poll: result already collected by TIC, none sealed here", {"session": flow.session_id[:8]})
    result = {**result, "status": "failed", "message": "BankID-identifieringen gick inte att hämta. Försök igen."}
    result.pop("user", None)
  return result


async def _poll(request: Request) -> Response:
  flow = read_bankid_flow(request.headers)
  body = await _body(request)
  # The login and signup panels ask on every mount whether this browser is mid-flow. "No" is the normal answer to that, so it is a 200 with
  # nothing in it; an active poll that has lost its flow gets the terminal 404.
  is_probe = body.get("probe") is True
  nothing_to_resume = JSONResponse({"data": None})
  if flow is None:
    log.info("poll no_session", {"reason": "no_flow", "probe": is_probe})
    return nothing_to_resume if is_probe else JSONResponse(_NO_SESSION, 404)

  # A flow answers only to its own mode, or a login started on /login would be picked up by the signup panel. Not cleared: it is still
  # legitimate for the page that started it.
  mode = body.get("mode")
  if mode != flow.mode:
    log.info("poll no_session", {"reason": "mode_mismatch", "probe": is_probe, "session": flow.session_id[:8]})
    return nothing_to_resume if is_probe and is_bankid_flow_mode(mode) else JSONResponse(_NO_SESSION, 404)

  # A newer /start can replace the shared cookie while an older tab still polls. A mount probe has no id yet and may discover it; every
  # active poll presents the id it got from /start or from that probe.
  if not is_probe and request.headers.get(BANKID_FLOW_ID_HEADER) != flow.flow_id:
    log.info("poll no_session", {"reason": "flow_mismatch", "session": flow.session_id[:8]})
    return JSONResponse(_NO_SESSION, 404)

  # Once sealed, nothing here asks TIC again: it hands a completed result out at most twice (#2471).
  sealed = open_bankid_result(flow)
  result: BankIdPollResponse | None
  if sealed:
    result = {"sessionId": flow.session_id, "status": "complete", "user": sealed}
    log.info("poll status", {"status": "complete", "source": "cookie"})
  else:
    result = await _poll_tic(flow)
    if result is None:
      return JSONResponse(_NO_SESSION, 404)

  # Only what the UI renders: this route is public, so whoever holds the flow cookie reads the answer, and the personnummer is never in it.
  # The name is withheld from a probe, which runs before the person here has confirmed the flow is theirs.
  data: dict[str, Any] = {"flowId": flow.flow_id} if is_probe else {}
  data |= {key: result[key] for key in ("status", "message", "hintCode", "qrStartToken", "qrStartSecret") if key in result}
  user = result.get("user")
  if user and not is_probe:
    data["user"] = {key: user[key] for key in ("givenName", "surname") if key in user}
  response = JSONResponse({"data": data})

  # A failed or cancelled order is not cleared either; the client settles on the status and the cookie expires.
  if result.get("status") == "complete":
    # Re-issued on every completed poll, so the signup e-mail step's budget runs from the last poll the person made; MAX_TOTAL_LIFE caps
    # the chain. The first observation also seals the identification.
    set_bankid_flow_cookies(
      response,
      BankIdFlowState(
        session_id=flow.session_id,
        flow_id=flow.flow_id,
        mode=flow.mode,
        user_id=flow.user_id,
        started_at=flow.started_at,
        expires_at=now_ms() + FLOW_VERIFIED_WINDOW_SECONDS * 1000,
        result=flow.result or _seal_if_possible(user),
      ),
    )
  return response


async def poll(request: Request, _ctx: ExtensionContext | None) -> Response:
  try:
    return await _poll(request)
  except TICAPIError as error:
    if error.code == "RATE_LIMIT_EXCEEDED":
      return JSONResponse({"error": "rate_limit", "message": "Rate limit exceeded"}, 429)
    if error.code == "TIMEOUT":
      log.error("poll timed out: TIC Identity API unreachable")
      return JSONResponse(_NOT_RESPONDING, 503)
    log.error("poll failed: TIC API error", {"statusCode": error.status_code, "code": error.code, "message": error.message})
    return JSONResponse(_UNAVAILABLE, 502)
  except Exception as error:
    log.error("poll failed: unexpected error", error)
    return JSONResponse({"error": "internal_error", "message": "Failed to poll BankID session"}, 500)


# ── /bankid/complete ───────────────────────────────────────────────────────────────────────────────────────────────


async def _complete_login(request: Request, flow: BankIdFlowState, user: BankIdUser, existing: dict[str, Any] | None) -> Response:
  session = _session(request)
  names = {key: user[key] for key in ("givenName", "surname") if key in user}
  no_account = JSONResponse({"error": "no_account", **names}, 404)
  if existing is None:
    # The person is sent to signup, which starts its own session.
    return _settled(no_account)

  user_id: UUID = existing["user_id"]
  sub = await BankIdRepository(session).sub_of(user_id)
  account = await identity_provider().get_user(sub)

  if existing["email_verified_at"] is None:
    refusal = await _refuse_pending_login(request, user_id, sub, account, no_account)
    if refusal is not None:
      return _settled(refusal)

  if account is None or not account.email:
    # A data problem: an identity without an address never completes, so the flow is not offered for resuming.
    return _settled(JSONResponse({"error": "session_invalid", "message": "User account not found"}, 500))

  if not await _consume_session(session, flow.session_id):
    return _settled(_refused("complete", "already_consumed", flow, mode=flow.mode))

  try:
    token = await bankid_session_exchange().mint(account)
  except Exception as error:
    log.error("session exchange failed for login", error)
    return _settled(JSONResponse({"error": "Failed to create session"}, 500))

  # So that /select-company sees the current roles.
  await fetch_and_store_enrichment(session, flow.session_id, user_id, user["personalNumber"])
  return _settled(JSONResponse({"data": {"tokenHash": token, "type": "magiclink", "isNewUser": False}}))


async def _refuse_pending_login(request: Request, user_id: UUID, sub: str, account: IdentityUser | None, no_account: Response) -> Response | None:
  """A login by a BankID identity whose address was never proven. None when it has been proven at the provider since: the identity is then
  promoted, and the login goes on.

  - The account was adopted through another credential (the real owner of the address set a password or signed in with Google): the pending
    link is revoked, so it can never be promoted, and the BankID holder is told there is no account, which for them is now true.
  - Otherwise it is still the unconfirmed shell the signup made: the confirmation mail is sent again (every attempt costs a BankID
    identification, which bounds the volume)."""
  session = _session(request)
  if account is None or has_foreign_credential(account):
    if account is not None:
      log.warn("pending bankid identity revoked at login: account adopted by another credential", {"userId": str(user_id)})
    await revoke_pending_identity(session, user_id, sub, account.app_metadata if account else None)
    return no_account

  if account.app_metadata.get("bankid_pending") is True:
    if account.email_verified:
      await reconcile_pending_bankid_identity(session, user_id, sub)
      identity = await BankIdRepository(session).identity_of(user_id)
      if identity is not None and identity["email_verified_at"] is not None:
        return None
  else:
    # The flag is what lets the sign-in promote the identity. A verified address without it was never proven for this BankID, so it is
    # proven anew by the mail.
    metadata = {**account.app_metadata, "bankid_pending": True}
    await identity_provider().update_user(sub, app_metadata=metadata, email_verified=False if account.email_verified else None)

  if account.email:
    sent = await send_bankid_signup_confirmation(sub=sub, email=account.email, host=_forwarded_host(request))
    if not sent.ok:
      log.warn("could not re-send bankid confirmation mail", {"userId": str(user_id), "step": sent.step})
  return JSONResponse(
    {
      "error": "email_unconfirmed",
      "message": "Bekräfta din e-postadress först. Vi har skickat ett nytt bekräftelsemail till adressen du angav när kontot skapades.",
    },
    403,
  )


async def _delete_account(session: AsyncSession, user_id: UUID | None, sub: str) -> None:
  """Our row and the provider's account, or neither of them."""
  async with session.begin_nested():
    if user_id is not None:
      await BankIdRepository(session).delete_account(user_id)
    await identity_provider().delete_user(sub)


async def _clear_stale_pending_signup(session: AsyncSession, user_id: UUID) -> bool:
  """The same BankID signs up again while an earlier signup is still pending (typo'd address, lost mail): clear the stale link so this
  attempt starts over with the address typed now. The stale account is deleted only while it is still the unconfirmed shell the signup
  made; if somebody else has adopted it, only the BankID link goes. False when it could not be cleared."""
  sub = await BankIdRepository(session).sub_of(user_id)
  account = await identity_provider().get_user(sub)
  if account is not None and is_unadopted_pending_account(account):
    try:
      await _delete_account(session, user_id, sub)
    except Exception as error:
      log.error("could not delete stale pending bankid signup", {"userId": str(user_id), "message": str(error)})
      return False
    log.info("stale pending bankid signup deleted for re-signup", {"userId": str(user_id)})
    return True
  if account is not None:
    log.warn("pending bankid identity revoked at re-signup: account adopted by another credential", {"userId": str(user_id)})
  return await revoke_pending_identity(session, user_id, sub, account.app_metadata if account else None)


async def _complete_signup(request: Request, flow: BankIdFlowState, user: BankIdUser, existing: dict[str, Any] | None, email: str) -> Response:
  session = _session(request)
  repository = BankIdRepository(session)
  if existing is not None and existing["email_verified_at"] is not None:
    return _settled(JSONResponse({"error": "already_linked", "message": "This BankID is already linked to an account"}, 409))
  if existing is not None and not await _clear_stale_pending_signup(session, existing["user_id"]):
    # Not settled: the identification is still good, only the stale link is in the way.
    return JSONResponse(_SIGNUP_FAILED, 500)

  # The invite-only brand domain gate, as POST /auth/signup applies it. After the existing-identity check, so a returning user is never
  # blocked, and not settled, so the visitor keeps the identification if the byrå allowlists them mid-flow.
  host = _forwarded_host(request)
  gate = await evaluate_brand_signup_gate(session, host=host, email=email, invite_token=read_invite_token_from_cookie_header(request.headers.get("cookie")))
  if not gate.allowed and gate.lookup_failed:
    return JSONResponse({"error": "brand_lookup_failed", "message": "Tillfälligt fel. Försök igen om en stund."}, 503)
  if not gate.allowed:
    return JSONResponse({"error": "signup_not_allowed", "message": "Registrering på den här domänen kräver inbjudan."}, 403)

  # The address came from the request body and nothing has proven it belongs to the person holding the BankID, so the account is created
  # unverified; confirming it here let anyone keep a BankID login into an account a stranger later adopted (security audit 2026-09). The
  # provider checks that the address is free, and gives the account a password nobody sees.
  personal_number = user["personalNumber"]
  personal_number_hash = hash_personal_number(personal_number)
  try:
    created = await identity_provider().create_user(email)
  except Exception as error:
    code = error.code if isinstance(error, IdentityError) else None
    if code == "email_exists":
      # Linking BankID to an existing account goes through /bankid/link, where a login proves the address first (CWE-287). Not settled:
      # nothing was consumed, and the person may simply have typed the wrong address.
      log.warn("bankid signup rejected: email already registered", {"sessionIdPrefix": flow.session_id[:8], "pnrHashPrefix": personal_number_hash[:8]})
      return JSONResponse(
        {"error": "account_exists", "message": "Det finns redan ett konto med den här e-postadressen. Logga in och koppla BankID under Inställningar."},
        409,
      )
    log.error(
      "createUser failed",
      {
        "emailHashPrefix": hashlib.sha256(email.encode()).hexdigest()[:8],
        "status": error.status if isinstance(error, IdentityError) else None,
        "code": code,
        "message": str(error),
      },
    )
    return JSONResponse(_SIGNUP_FAILED, 500)

  # All or nothing: an account left half made strands the person, whose retry meets account_exists on a password they never saw.
  sub = created.sub
  user_id: UUID | None = None

  async def roll_back(step: str) -> None:
    try:
      await _delete_account(session, user_id, sub)
    except Exception as error:
      log.error(f"signup rollback after failed {step} could not delete user: orphaned account", {"userId": str(user_id), "message": str(error)})

  try:
    async with session.begin_nested():
      user_id = (await user_service.get_or_create_by_sub(session, sub, email, email_verified=False)).id
      await repository.set_full_name(user_id, user.get("name"))
  except Exception as error:
    log.error("signup account row failed", error)
    user_id = None
    await roll_back("account row")
    return JSONResponse(_SIGNUP_FAILED, 500)

  # Pending, not linked: bankid_linked (which skips TOTP MFA) is set when the address is proven. has_password false records that nobody
  # knows the generated password.
  try:
    await identity_provider().update_user(sub, app_metadata={"bankid_pending": True, "has_password": False}, user_metadata={"full_name": user.get("name")})
  except Exception as error:
    log.error("signup app_metadata update failed", {"message": str(error), "code": error.code if isinstance(error, IdentityError) else None})
    await roll_back("app_metadata update")
    return JSONResponse(_SIGNUP_FAILED, 500)

  inserted = await repository.insert_identity(
    user_id=user_id,
    personal_number_hash=personal_number_hash,
    personal_number_enc=encrypt_personal_number(personal_number),
    given_name=user.get("givenName"),
    surname=user.get("surname"),
    email_verified_at=None,
  )
  if inserted.error is not None:
    log.error("insert bankid_identities failed", {"message": db_message(inserted.error), "code": sqlstate(inserted.error)})
    await roll_back("bankid_identities insert")
    return JSONResponse(_SIGNUP_FAILED, 500)

  # Claimed after create_user, so account_exists leaves the flow reusable, and before the mail, so two tabs cannot both send one.
  if not await _consume_session(session, flow.session_id):
    await roll_back("session already consumed")
    return _settled(_refused("complete", "already_consumed", flow, mode=flow.mode))

  try:
    sent = await send_bankid_signup_confirmation(sub=sub, email=email, host=host)
  except Exception:
    await roll_back("confirmation mail")
    raise
  if not sent.ok:
    log.error("bankid signup confirmation mail failed", {"step": sent.step, "message": sent.message})
    await roll_back(f"confirmation mail ({sent.step})")
    return _settled(JSONResponse({"error": "internal_error", "message": "Kunde inte skicka bekräftelsemailet. Försök igen."}, 500))

  # The register page says that creating an account accepts the terms and the DPA: recorded once the account can no longer be rolled back.
  # Never fails the signup.
  try:
    async with session.begin_nested():
      await record_signup_acceptances(session, user_id)
  except Exception as error:
    log.error("signup acceptance not recorded", {"userId": str(user_id), "reason": repr(error)})

  await fetch_and_store_enrichment(session, flow.session_id, user_id, personal_number)
  # The answer of POST /auth/signup, so the register page shows its "check your inbox" screen. No session, no token.
  return _settled(JSONResponse({"data": {"status": "confirmation_sent", "email": email}}))


async def _complete(request: Request) -> Response:
  # The session and the mode come from the signed cookie, never the body: a caller who could name both could complete any session it had
  # seen, in whatever flow suited it.
  flow = read_bankid_flow(request.headers)
  if flow is None:
    return _refused("complete", "no_flow")
  if request.headers.get(BANKID_FLOW_ID_HEADER) != flow.flow_id:
    # A newer flow replaced the shared cookie after this tab started.
    return _refused("complete", "flow_mismatch", flow)
  if flow.mode == "link":
    return _refused("complete", "link_mode", flow)

  typed = (await _body(request)).get("email")
  email = js_trim(typed).lower() if isinstance(typed, str) else ""
  if flow.mode == "signup" and not email:
    log.warn("complete refused", {"reason": "signup_no_email", "session": flow.session_id[:8]})
    return JSONResponse({"error": "email is required for signup"}, 400)

  user = await _completed_user(flow, "complete")
  if user is None:
    return _settled(JSONResponse(_SESSION_INVALID, 400))

  lookup = await BankIdRepository(_session(request)).identity_by_hash(hash_personal_number(user["personalNumber"]))
  if lookup.error is not None:
    # Must not read as "no account", which would send every returning BankID user to signup. Not settled: the identification survives a
    # retry.
    log.error("bankid_identities lookup failed", {"code": sqlstate(lookup.error), "message": db_message(lookup.error)})
    return JSONResponse({"error": "service_unavailable", "message": "Tillfälligt fel. Försök igen om en stund."}, 503)

  if flow.mode == "login":
    return await _complete_login(request, flow, user, lookup.first)
  return await _complete_signup(request, flow, user, lookup.first, email)


async def complete(request: Request, _ctx: ExtensionContext | None) -> Response:
  try:
    return await _complete(request)
  except TICAPIError as error:
    log.error("complete failed: TIC API error", {"statusCode": error.status_code, "code": error.code, "message": error.message})
    if error.code == "TIMEOUT":
      return JSONResponse(_NOT_RESPONDING, 503)
    return JSONResponse({"error": "service_unavailable", "message": "BankID verification failed"}, 502)
  except Exception as error:
    log.error("complete failed: unexpected error", error)
    return JSONResponse({"error": "internal_error", "message": "Failed to complete BankID authentication"}, 500)


# ── /bankid/cancel, /bankid/link and /bankid/unlink ────────────────────────────────────────────────────────────────


async def cancel(request: Request, _ctx: ExtensionContext | None) -> Response:
  """End whatever flow this browser holds: with no id to name, it cannot be aimed at anyone else's session."""
  try:
    flow = read_bankid_flow(request.headers)
  except Exception:
    flow = None
  if flow is not None and request.headers.get(BANKID_FLOW_ID_HEADER) != flow.flow_id:
    # A newer tab replaced the shared cookie: this caller settles its own stale UI only.
    return JSONResponse({"data": {"cancelled": False, "replaced": True}})
  if flow is not None:
    try:
      await bankid_client.cancel_bankid_session(flow.session_id)
    except Exception as error:
      log.error("cancel failed", error)
  return _settled(JSONResponse({"data": {"cancelled": True}}))


async def _set_linked(sub: str, linked: bool) -> None:
  """bankid_linked in app_metadata, which waives TOTP MFA. update_user replaces the whole map, so the other keys are read and kept: losing
  has_password would hide the set-password escape hatch from a user with no other login. A failure is logged only, as Accounted ignored
  it."""
  try:
    provider = identity_provider()
    account = await provider.get_user(sub)
    if account is not None:
      await provider.update_user(sub, app_metadata={**account.app_metadata, "bankid_linked": linked})
  except Exception as error:
    log.error("could not update bankid_linked", {"linked": linked, "message": str(error)})


async def _link(request: Request) -> Response:
  auth = await _authenticated(request)
  if auth.error is not None or auth.user is None or auth.info is None:
    return auth.error or JSONResponse({"error": "Unauthorized"}, 401)
  user_id = auth.user.id

  # The cookie, not the body, and only a session opened for linking: a session started to sign somebody else in must not bind their
  # personnummer to whoever is signed in on this browser.
  flow = read_bankid_flow(request.headers)
  if flow is None or flow.mode != "link":
    return _refused("link", "mode_mismatch" if flow else "no_flow")
  if request.headers.get(BANKID_FLOW_ID_HEADER) != flow.flow_id:
    return _refused("link", "flow_mismatch", flow)
  # Mode alone is not enough: a link flow somebody else started and abandoned here would bind their identity to this account, and they could
  # then sign in as this user with their own BankID.
  if flow.user_id != str(user_id):
    return _refused("link", "other_user")

  user = await _completed_user(flow, "link")
  if user is None:
    return _settled(JSONResponse(_LINK_SESSION_INVALID, 400))

  session = _session(request)
  repository = BankIdRepository(session)
  personal_number = user["personalNumber"]
  personal_number_hash = hash_personal_number(personal_number)
  existing = (await repository.identity_by_hash(personal_number_hash)).first
  if existing is not None and existing["user_id"] != user_id:
    return _settled(JSONResponse({"error": "already_linked", "message": "This BankID is already linked to another account"}, 409))
  if existing is not None:
    return _settled(JSONResponse({"data": {"linked": True, "alreadyLinked": True}}))

  if not await _consume_session(session, flow.session_id):
    return _settled(_refused("link", "already_consumed", flow))

  # The caller is signed in, so the address on the account is theirs: verified from the start (NULL would make this a pending link).
  inserted = await repository.insert_identity(
    user_id=user_id,
    personal_number_hash=personal_number_hash,
    personal_number_enc=encrypt_personal_number(personal_number),
    given_name=user.get("givenName"),
    surname=user.get("surname"),
    email_verified_at=datetime.now(UTC),
  )
  if inserted.error is not None:
    log.error("link insert failed", {"message": db_message(inserted.error), "code": sqlstate(inserted.error)})
    return _settled(JSONResponse({"error": "Failed to link BankID"}, 500))

  await _set_linked(auth.info.sub, True)
  return _settled(JSONResponse({"data": {"linked": True}}))


async def link(request: Request, _ctx: ExtensionContext | None) -> Response:
  try:
    return await _link(request)
  except TICAPIError as error:
    log.error("link failed: TIC API error", {"statusCode": error.status_code, "code": error.code, "message": error.message})
    return JSONResponse(_UNAVAILABLE, 502)
  except Exception as error:
    log.error("link failed: unexpected error", error)
    return JSONResponse({"error": "internal_error", "message": "Failed to link BankID"}, 500)


def _unlink_failed() -> Response:
  return JSONResponse({"error": "Failed to unlink BankID"}, 500)


async def unlink(request: Request, _ctx: ExtensionContext | None) -> Response:
  try:
    auth = await _authenticated(request)
    if auth.error is not None or auth.user is None or auth.info is None:
      return auth.error or JSONResponse({"error": "Unauthorized"}, 401)
    deleted = await BankIdRepository(_session(request)).delete_identity(auth.user.id)
    if deleted.error is not None:
      log.error("unlink delete failed", {"message": db_message(deleted.error), "code": sqlstate(deleted.error)})
      return _unlink_failed()
    # MFA enforcement resumes.
    await _set_linked(auth.info.sub, False)
    return JSONResponse({"data": {"unlinked": True}})
  except Exception as error:
    log.error("unlink failed", error)
    return _unlink_failed()
