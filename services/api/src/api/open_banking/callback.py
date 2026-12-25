"""GET /extensions/enable-banking/callback: the Enable Banking PSD2 OAuth callback (port of
src/app/api/extensions/enable-banking/callback/route.ts, banking.api.01).

Fast outcomes (bank denial, bad parameters, unknown state, another initiator) answer a 307. The success path streams
an interim "Slutför bankanslutningen" page while the slow work runs (session exchange with Enable Banking,
cash-account mirroring), then streams a client-side redirect. The finalize work runs as its own task: a closed tab
cancels the stream, not the task, so the session persistence, the mirror and the consent_granted audit event are
not lost.

The connector branch: a self-hosted instance started the authorization through the hosted connect proxy (outside this
repo since the f55bc8614 pin), which replaced the upstream state with a signed connector state carrying the instance's
return URL; the browser is bounced back there with the code, no session is created here.

Every helper is called through its module so a test replaces it the way the TS test mocked the module.
"""

import asyncio
import re
from collections.abc import AsyncIterator, Mapping
from typing import Any
from urllib.parse import parse_qsl, quote, quote_plus, urlsplit, urlunsplit

import structlog
from fastapi import Request
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse, RedirectResponse, Response, StreamingResponse

from api.auth import oauth_flow_binding
from api.auth.require_auth import UnmarkedUserInfo
from api.cash_accounts import configuration
from api.cash_accounts import service as cash_accounts_service
from api.cash_accounts.ledger_slots import normalize_iban
from api.cash_accounts.mirror_card_account import is_mirror_card_account
from api.common import error_messages
from api.common.security.csp import request_csp_nonce
from api.companies import trusted_origin
from api.events.bus import event_bus
from api.events.types import BankConnectionConsentDenied, BankConnectionConsentGranted, BankConnectionFinalizeFailed, event
from api.mcp import service as connect
from api.open_banking import api_client, finalize_page, session_revocation, session_sharing, supersede
from api.open_banking.account_currency import resolve_account_currency
from api.open_banking.endpoints import router
from api.postgres import DBSession
from api.users.service import user_service

log = structlog.get_logger("enable-banking/callback")
AUDIT_EMIT_FAILED = "audit event emit failed"

# Shown in the settings banner when the session exchange or finalize fails. User-facing, so Swedish.
FINALIZE_FAILED_MESSAGE = "Anslutningen kunde inte slutföras. Försök igen om en stund."

_CODE_PATTERN = re.compile(r"[a-zA-Z0-9._~+/-]{8,2048}")
_SESSION_EXPIRY = re.compile(r"session.?expired|expired.?session|closed.?session|session.?closed|invalid.?session|session.?not.?found", re.IGNORECASE)


def encode_uri_component(value: str) -> str:
  return quote(value, safe="-_.!~*'()")


def form_encode(pairs: list[tuple[str, str]]) -> str:
  """URLSearchParams.toString(): application/x-www-form-urlencoded, space as '+', only *-._ and alphanumerics kept."""
  return "&".join(f"{quote_plus(k, safe='*-._')}={quote_plus(v, safe='*-._')}" for k, v in pairs)


def _set_params(url: str, updates: list[tuple[str, str]]) -> str:
  """new URL(url) with searchParams.set(...) per update (the first occurrence replaced in place, later ones dropped,
  a new key appended), serialized as URL.toString() does."""
  parts = urlsplit(url)
  pairs = parse_qsl(parts.query, keep_blank_values=True)
  for key, value in updates:
    idx = next((i for i, (k, _) in enumerate(pairs) if k == key), None)
    if idx is None:
      pairs.append((key, value))
    else:
      pairs[idx] = (key, value)
      pairs = [p for i, p in enumerate(pairs) if i <= idx or p[0] != key]
  path = parts.path or ("/" if parts.scheme in ("http", "https") else "")
  return urlunsplit((parts.scheme, parts.netloc, path, form_encode(pairs), parts.fragment))


def _redirect(url: str) -> Response:
  return RedirectResponse(url, status_code=307)


def _ok(error: BaseException) -> str:
  return str(error)


async def _emit(session: AsyncSession, payload: Any, event_type: str, connection_id: str) -> None:
  try:
    await event_bus.emit(event(payload), session=session)
  except Exception as emit_error:
    log.error(AUDIT_EMIT_FAILED, error=str(emit_error), eventType=event_type, connectionId=connection_id)  # noqa: TRY400 - the TS log.error


async def _find_pending(session: AsyncSession, state: str, columns: str) -> dict[str, Any] | None:
  """`.eq('oauth_state', state).in('status', ['pending','expired','error']).single()`: None unless exactly one row."""
  async with session.begin_nested():
    rows = (
      (await session.execute(text(f"SELECT {columns} FROM bank_connections WHERE oauth_state = :s AND status IN ('pending','expired','error')"), {"s": state}))
      .mappings()
      .all()
    )
  if len(rows) != 1:
    return None
  return {k: (str(v) if k in ("id", "user_id", "company_id") and v is not None else v) for k, v in dict(rows[0]).items()}


async def _handle_denial(session: AsyncSession, error: str, error_description: str | None, state: str | None, base_url: str) -> Response:
  user_message = error_messages.get_bank_connection_error_message(error, error_description)
  denial_reason = error_messages.classify_bank_connection_denial(error, error_description)
  # Whatever the bank answers here is the bank's outcome, not a failure of ours: warn level, with the classified reason
  # in the line so a fullmakt problem stays filterable apart from the cancels.
  log_reason = denial_reason or "provider_error"
  log.warning("[enable-banking] Bank authorization denied", error=error, error_description=error_description, reason=log_reason, has_state=bool(state))

  if state:
    try:
      pending = await _find_pending(session, state, "id, user_id, company_id, bank_name, psu_type, status, oauth_origin")
      if pending:
        log.warning(
          "[enable-banking] Authorization denied details",
          connection_id=pending["id"],
          user_id=pending["user_id"],
          bank_name=pending["bank_name"],
          error_code=error,
          error_description=error_description,
          reason=log_reason,
        )
        # Each write was its own committed call in the TS; a failed one is logged and the denial still redirects.
        try:
          async with session.begin_nested():
            if pending["status"] == "pending":
              # A fresh connect that never became a connection: delete the row instead of parking it in 'error'.
              await session.execute(
                text("DELETE FROM bank_connections WHERE id = :id AND company_id = :c AND oauth_state = :s AND status = 'pending'"),
                {"id": pending["id"], "c": pending["company_id"], "s": state},
              )
            else:
              # Reconnect of an established connection: keep the row and surface the failure on it; a session expiry
              # during authorization itself is 'expired' so the panel offers the reconnect.
              expiry = bool(_SESSION_EXPIRY.search(f"{error} {error_description or ''}"))
              await session.execute(
                text("""UPDATE bank_connections SET status = :st, error_message = :m, oauth_state = NULL
                         WHERE id = :id AND company_id = :c AND oauth_state = :s AND status IN ('pending','expired','error')"""),
                {"st": "expired" if expiry else "error", "m": user_message, "id": pending["id"], "c": pending["company_id"], "s": state},
              )
        except DBAPIError as write_error:
          # supabase-js returned {error} without throwing: the emit and the detailed redirect still happen.
          log.error("[enable-banking] Failed to clean up pending bank connection:", error=str(write_error))  # noqa: TRY400
        await session.commit()
        await _emit(
          session,
          BankConnectionConsentDenied(
            connection_id=pending["id"],
            bank_name=pending["bank_name"],
            psu_type=pending["psu_type"],
            error_code=error,
            error_description=error_description,
            prior_status=pending["status"],
            user_id=pending["user_id"],
            company_id=pending["company_id"],
          ),
          "bank_connection.consent_denied",
          pending["id"],
        )
        await session.commit()
        params: list[tuple[str, str]] = [("bank_error", user_message)]
        if pending["bank_name"]:
          params.append(("bank_name", pending["bank_name"]))
        params.append(("bank_error_code", error))
        if denial_reason:
          params.append(("bank_error_reason", denial_reason))
        if pending["psu_type"]:
          params.append(("psu_type", pending["psu_type"]))
        origin = await trusted_origin.resolve_trusted_app_origin(pending["oauth_origin"], on_lookup_failure="canonical", session=session)
        return _redirect(f"{origin}/settings/banking?{form_encode(params)}")
    except Exception as cleanup_error:
      log.error("[enable-banking] Failed to clean up pending bank connection:", error=str(cleanup_error))  # noqa: TRY400

  return _redirect(f"{base_url}/settings/banking?bank_error={encode_uri_component(user_message)}")


def _wants_json(request: Request) -> bool:
  """The web hop's call (apps/web/src/lib/banking/enable-banking-callback.ts) asks for JSON; a browser navigation
  (the bank's own redirect) never sends `Accept: application/json`."""
  return "application/json" in request.headers.get("accept", "").lower()


@router.get("/extensions/enable-banking/callback", summary="Enable Banking PSD2 authorization callback", response_model=None)
async def enable_banking_callback(request: Request, session: DBSession, info: UnmarkedUserInfo) -> Response:
  """The bank redirects the browser to the web app's /extensions/enable-banking/callback, which calls this route with
  the bearer and `Accept: application/json` (DECISIONS banking gate). In that mode every 307 answers 200
  `{"redirect": url}` and the finalize work answers once it is done, with the URL the streamed page would have sent
  the tab to; the web page shows the finalize shell meanwhile and navigates. A navigation without the header keeps
  the redirects and the streamed page."""
  json_hop = _wants_json(request)
  response = await _callback(request, session, info, json_hop=json_hop)
  if json_hop and isinstance(response, RedirectResponse):
    return JSONResponse({"redirect": response.headers["location"]}, headers={"Cache-Control": "no-store"})
  return response


async def _callback(request: Request, session: AsyncSession, info: Any, *, json_hop: bool) -> Response:
  query = request.query_params
  code = query.get("code")
  state = query.get("state")
  error = query.get("error")
  error_description = query.get("error_description")
  # Present in connector mode only: the hosted callback echoes the signed connector state back to this instance.
  connector_state = query.get("connector_state")

  base_url = trusted_origin.get_canonical_app_origin()

  if connect.is_connector_state(state):
    verified = connect.verify_connector_state(state or "")
    if not verified.get("ok") or verified["payload"].get("svc") != "bank":
      reason = "wrong_service" if verified.get("ok") else str(verified.get("reason"))
      return _redirect(f"{base_url}/?connector_error={encode_uri_component(reason)}")
    payload = verified["payload"]
    updates: list[tuple[str, str]] = []
    if error:
      updates.append(("error", error))
    if error_description:
      updates.append(("error_description", error_description))
    if code:
      updates.append(("code", code))
    if payload.get("st"):
      updates.append(("state", payload["st"]))
    updates.append(("connector_state", state or ""))
    return _redirect(_set_params(payload["ret"], updates))

  if error:
    return await _handle_denial(session, error, error_description, state, base_url)

  if not code or not state:
    return _redirect(f"{base_url}/settings/banking?bank_error={encode_uri_component(error_messages.get_bank_connection_error_message('missing_parameters'))}")
  if not _CODE_PATTERN.fullmatch(code):
    return _redirect(f"{base_url}/settings/banking?bank_error={encode_uri_component(error_messages.get_bank_connection_error_message('invalid_code_format'))}")

  find_error: str | None = None
  try:
    pending = await _find_pending(session, state, "id, user_id, company_id, bank_name, status, session_id, accounts_data, oauth_origin")
  except DBAPIError as e:
    pending, find_error = None, str(e.orig)
  if pending is None:
    # No row is the person's outcome: an old tab, a callback that already completed, or an attempt replaced by a newer
    # one. Only a failed lookup is ours.
    if find_error:
      log.error("[enable-banking] No pending connection for oauth_state", findError=find_error, state=state, hasCode=bool(code))
    else:
      log.warning("[enable-banking] No pending connection for oauth_state", state=state, hasCode=bool(code))
    return _redirect(f"{base_url}/settings/banking?bank_error={encode_uri_component(error_messages.get_bank_connection_error_message('invalid_state'))}")

  return_origin = await trusted_origin.resolve_trusted_app_origin(pending["oauth_origin"], on_lookup_failure="canonical", session=session)

  async def read_session_user_id() -> str | None:
    if info is None:
      return None
    user = await user_service.get_or_create_by_sub(session, info.sub, info.email)
    return str(user.id)

  initiator = await oauth_flow_binding.require_flow_initiator(
    request, pending["user_id"], read_session_user_id=read_session_user_id, flow="enable-banking.callback", return_origin=return_origin
  )
  if not initiator.ok:
    if initiator.reason == "no_session":
      assert initiator.response is not None
      return initiator.response
    params = [("bank_error", oauth_flow_binding.FLOW_INITIATOR_MISMATCH_MESSAGE)]
    if pending["bank_name"]:
      params.append(("bank_name", pending["bank_name"]))
    return _redirect(f"{return_origin}/settings/banking?{form_encode(params)}")

  async def finalize() -> str:
    try:
      return await finalize_connection(session, pending, code, connector_state, state)
    except Exception as finalize_error:
      reason = str(finalize_error)
      # A named PT409 refusal from finalize_bank_callback is the finalizer refusing on purpose; anything else is a real
      # failure.
      if getattr(finalize_error, "code", None) == "PT409":
        log.warning("[enable-banking] Callback error", message=reason, connectionId=pending["id"])
      else:
        log.exception("[enable-banking] Callback error", message=reason, name=type(finalize_error).__name__, connectionId=pending["id"])
      await _emit(
        session,
        BankConnectionFinalizeFailed(
          connection_id=pending["id"],
          bank_name=pending["bank_name"],
          reason=reason,
          prior_status=pending["status"],
          user_id=pending["user_id"],
          company_id=pending["company_id"],
        ),
        "bank_connection.finalize_failed",
        pending["id"],
      )
      return await cleanup_failed_finalize(session, pending, state)

  task = asyncio.create_task(finalize())
  if json_hop:
    try:
      target_path = await asyncio.shield(task)
    except asyncio.CancelledError:
      # The tab closed: the finalize work completes regardless, as on the streamed page.
      await task
      raise
    return JSONResponse({"redirect": f"{return_origin}{target_path}"}, headers={"Cache-Control": "no-store"})
  csp_nonce = request_csp_nonce(request.headers)
  csp = "; ".join(
    ["default-src 'none'", f"script-src 'nonce-{csp_nonce}'", "style-src 'unsafe-inline'", "base-uri 'none'", "form-action 'self'", "frame-ancestors 'none'"]
  )

  async def stream() -> AsyncIterator[bytes]:
    yield finalize_page.render_finalize_shell(pending["bank_name"], csp_nonce).encode()
    try:
      target_path = await asyncio.shield(task)
    except asyncio.CancelledError:
      # The tab closed: the finalize work completes regardless (the request's session stays open until it does).
      await task
      raise
    yield finalize_page.render_finalize_redirect(f"{return_origin}{target_path}", csp_nonce).encode()

  return StreamingResponse(
    stream(),
    headers={"Content-Type": "text/html; charset=utf-8", "Content-Security-Policy": csp, "Cache-Control": "no-store", "X-Accel-Buffering": "no"},
  )


async def finalize_connection(session: AsyncSession, pending: dict[str, Any], code: str, connector_state: str | None, oauth_state: str) -> str:
  """Exchange the code for a PSD2 session, persist the account metadata and mirrors, emit the audit event. Returns
  the app-relative redirect target. A failure after the exchange revokes the new consent unless something holds
  it."""
  async with session.begin_nested():
    snapshot = await configuration.read_bank_callback_configuration(session, pending["company_id"], pending["user_id"], pending["id"], oauth_state)
  pending = {**pending, **snapshot["connection"], "accounts_data": snapshot["connection"]["accounts_data"]}
  log.info("Exchanging code for session", connectionId=pending["id"], userId=pending["user_id"], codeLength=len(code))
  session_data = await api_client.create_session(code, connector_state or None)
  try:
    # Preparation reads and the finalizer's writes share one savepoint: a failure leaves nothing behind.
    async with session.begin_nested():
      receipt = await prepare_bank_session(session, pending, session_data, oauth_state, snapshot["token"])
    await session.commit()
  except Exception:
    try:
      await session_revocation.revoke_unused_session(session, session_data["session_id"])
    except Exception:
      log.warning("unused callback consent cleanup was not confirmed", connectionId=pending["id"])
    raise
  return await finish_bank_session(session, pending, session_data, receipt)


def _currency_of(row: Mapping[str, Any]) -> str:
  return resolve_account_currency(row.get("currency"))


def _iban_compatible(a: Any, b: Any) -> bool:
  na, nb = normalize_iban(a), normalize_iban(b)
  return not na or not nb or na == nb


def _compatible(prior: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
  return _currency_of(prior) == _currency_of(current) and _iban_compatible(prior.get("iban"), current.get("iban"))


async def read_connection_mirrors(session: AsyncSession, company_id: str, connection_id: str) -> list[dict[str, Any]]:
  """The connection's current cash-account mirrors (a failed read fails the attempt)."""
  rows = (
    (
      await session.execute(
        text("SELECT id, external_uid, ledger_account, iban, currency FROM cash_accounts WHERE company_id = :c AND bank_connection_id = :b"),
        {"c": company_id, "b": connection_id},
      )
    )
    .mappings()
    .all()
  )
  return [{**dict(r), "id": str(r["id"])} for r in rows]


async def prepare_bank_session(
  session: AsyncSession, pending: dict[str, Any], session_data: Mapping[str, Any], oauth_state: str, expected_token: str
) -> dict[str, Any]:
  """persistBankSession up to the committed finalizer receipt: the account metadata, the cross-company guard, the
  mirror plan and finalize_bank_callback."""
  user_id = pending["user_id"]
  session_id = session_data["session_id"]
  accounts = list(session_data.get("accounts") or [])
  consent_expires_at = (session_data.get("access") or {}).get("valid_until")
  log.info(
    "Session created successfully",
    connectionId=pending["id"],
    sessionId="[REDACTED]",
    accountCount=len(accounts),
    consentExpiresAt=consent_expires_at,
  )

  # GDPR data minimization: only the metadata the user needs to pick which accounts to sync; balances come with the
  # first sync of an enabled account.
  prior_accounts: list[dict[str, Any]] = list(pending.get("accounts_data") or [])
  prior_by_new_uid: dict[str, dict[str, Any]] = {}
  accounts_metadata: list[dict[str, Any]] = []
  for account in accounts:
    account_id = account.get("account_id") or {}
    iban = normalize_iban(account_id.get("iban"))
    same_iban = [p for p in prior_accounts if normalize_iban(p.get("iban")) == iban] if iban else []
    known = next((p for p in prior_accounts if p.get("uid") == account["uid"] and _iban_compatible(p.get("iban"), iban)), None) or (
      same_iban[0] if len(same_iban) == 1 else None
    )
    currency = resolve_account_currency(account.get("currency"), [known.get("currency") if known else None])
    prior = next((p for p in prior_accounts if p.get("uid") == account["uid"] and _compatible(p, {"currency": currency, "iban": iban})), None)
    if prior is None and iban:
      matches = [p for p in prior_accounts if _currency_of(p) == currency and normalize_iban(p.get("iban")) == iban]
      if len(matches) > 1:
        raise RuntimeError("Bank callback identity ambiguous")
      prior = matches[0] if matches else None
    if prior is not None:
      prior_by_new_uid[account["uid"]] = prior
    stored: dict[str, Any] = {"uid": account["uid"]}
    stored_iban = account_id.get("iban") if account_id.get("iban") is not None else (prior.get("iban") if prior else None)
    if stored_iban is not None:
      stored["iban"] = stored_iban
    bban = api_client.extract_bban(account)
    if bban is not None:
      stored["bban"] = bban
    name = account.get("name") or account.get("product")
    if name is not None:
      stored["name"] = name
    stored["currency"] = currency
    stored["enabled"] = (prior or {}).get("enabled") is not False
    stored["dedup_scope"] = (prior or {}).get("dedup_scope") or normalize_iban((prior or {}).get("iban")) or (prior or {}).get("uid") or iban or account["uid"]
    accounts_metadata.append(stored)

  # Pair retired no-IBAN resources only when exactly one unmatched account remains on each side in that currency.
  paired_prior_uid_by_new_uid: dict[str, str] = {}
  matched_prior_uids = {p.get("uid") for p in prior_by_new_uid.values()}
  for account in accounts_metadata:
    if account["uid"] in prior_by_new_uid or normalize_iban(account.get("iban")):
      continue
    old = [p for p in prior_accounts if p.get("uid") not in matched_prior_uids and _currency_of(p) == account["currency"]]
    fresh = [a for a in accounts_metadata if a["uid"] not in prior_by_new_uid and a["currency"] == account["currency"]]
    if len(old) != 1 or len(fresh) != 1 or normalize_iban(old[0].get("iban")):
      continue
    prior = old[0]
    account["dedup_scope"] = prior.get("dedup_scope") or prior.get("uid")
    account["enabled"] = prior.get("enabled") is not False
    paired_prior_uid_by_new_uid[account["uid"]] = prior["uid"]
    prior_by_new_uid[account["uid"]] = prior
    matched_prior_uids.add(prior.get("uid"))

  # Cross-company guard: accounts another of the user's companies books are stored disabled and flagged, and skipped
  # by the mirror; accounts this row carried before keep their own state.
  cross_company = await session_sharing.fetch_cross_company_account_context(session, user_id, pending["company_id"], pending["id"])
  guard_disabled_uids: set[str] = set()
  claimed_count = 0
  for account in accounts_metadata:
    normalized_iban = normalize_iban(account.get("iban"))
    if account["uid"] in prior_by_new_uid:
      if account.get("enabled") is False and cross_company is not None:
        claim = cross_company.claims.get(normalized_iban) if normalized_iban else None
        if claim is not None:
          account["claimed_by_company_id"] = claim.company_id
          if claim.company_name:
            account["claimed_by_company_name"] = claim.company_name
          guard_disabled_uids.add(account["uid"])
          claimed_count += 1
      if account.get("enabled") is False and is_mirror_card_account(account):
        guard_disabled_uids.add(account["uid"])
      continue
    if is_mirror_card_account(account):
      account["enabled"] = False
      guard_disabled_uids.add(account["uid"])
      continue
    if cross_company is None:
      # Fail closed: without the claim set a free account cannot be told from one another company books.
      account["enabled"] = False
      guard_disabled_uids.add(account["uid"])
      continue
    claim = cross_company.claims.get(normalized_iban) if normalized_iban else None
    if claim is not None:
      account["enabled"] = False
      account["claimed_by_company_id"] = claim.company_id
      if claim.company_name:
        account["claimed_by_company_name"] = claim.company_name
      guard_disabled_uids.add(account["uid"])
      claimed_count += 1
      continue
    if normalized_iban and normalized_iban in cross_company.deselected_ibans:
      account["enabled"] = False
      account["deselected_elsewhere"] = True
      guard_disabled_uids.add(account["uid"])
  if cross_company is None:
    log.error("cross-company claim lookup failed: storing new accounts deselected", connectionId=pending["id"])
  elif claimed_count > 0:
    log.warning(
      "session covers accounts claimed by sibling companies",
      connectionId=pending["id"],
      companyId=pending["company_id"],
      claimedCount=claimed_count,
      accountCount=len(accounts_metadata),
    )

  # Preparation performs reads only: every chart row, consent change and mirror is applied by the finalizer.
  mirrored_rows = await read_connection_mirrors(session, pending["company_id"], pending["id"])
  mirrored_by_uid = {r["external_uid"]: r for r in mirrored_rows}
  own_rows: dict[str, dict[str, Any]] = {}
  for account in accounts_metadata:
    prior = prior_by_new_uid.get(account["uid"])
    row = mirrored_by_uid.get(prior.get("uid") if prior else account["uid"])
    if row is not None and _compatible(row, account):
      own_rows[account["uid"]] = row
  assigned_ledgers = {row["ledger_account"] for row in own_rows.values()}
  # The accounts placed below: the seeded row goes to the one its onboarding payment details name, not to whichever the
  # bank lists first (crm#1498).
  placed = [account for account in accounts_metadata if account["uid"] not in own_rows and account["uid"] not in guard_disabled_uids]
  mirrors: list[dict[str, Any]] = []
  for account in accounts_metadata:
    own = own_rows.get(account["uid"])
    # Guard-disabled new accounts must never promote the manual primary.
    if account["uid"] in guard_disabled_uids and own is None:
      continue
    if own is not None:
      resolved: dict[str, Any] | None = {"ledgerAccount": own["ledger_account"], "reuseCashAccountId": own["id"]}
    else:
      resolved = await cash_accounts_service.resolve_psd2_ledger_account(
        session,
        pending["company_id"],
        user_id,
        {
          "iban": account.get("iban"),
          "bban": account.get("bban"),
          "currency": account["currency"],
          "accountName": account.get("name"),
          "consent": placed,
          "exclude": assigned_ledgers,
          "prepareOnly": True,
        },
      )
    if not resolved:
      raise RuntimeError("Bank callback ledger allocation failed")
    account["ledger_account"] = resolved["ledgerAccount"]
    assigned_ledgers = {*assigned_ledgers, resolved["ledgerAccount"]}
    mirrors.append({"uid": account["uid"], "ledger_account": resolved["ledgerAccount"], "reuse_cash_account_id": resolved["reuseCashAccountId"]})

  receipt = await configuration.finalize_bank_callback(
    session,
    {
      "companyId": pending["company_id"],
      "userId": user_id,
      "connectionId": pending["id"],
      "oauthState": oauth_state,
      "expectedToken": expected_token,
      "sessionId": session_id,
      "consentExpires": consent_expires_at,
      "accounts": accounts_metadata,
      "mirrors": mirrors,
      "noIbanPairs": paired_prior_uid_by_new_uid,
    },
  )
  return receipt


async def finish_bank_session(session: AsyncSession, pending: Mapping[str, Any], session_data: Mapping[str, Any], receipt: Mapping[str, Any]) -> str:
  """persistBankSession after the finalizer committed: carry the renewal to sharing companies, finish the
  supersession, revoke the replaced consent, emit consent_granted. None of these undo the committed callback."""
  user_id = pending["user_id"]
  session_id = session_data["session_id"]
  accounts = list(session_data.get("accounts") or [])
  consent_expires_at = (session_data.get("access") or {}).get("valid_until")
  updated = receipt["connection"]

  # A renewed consent belongs to every company that shared the old session, including consents on superseded rows.
  replaced = [sid for sid in dict.fromkeys([receipt["old_session_id"], *[row.get("session_id") for row in receipt["superseded"]]]) if sid and sid != session_id]
  for old_session_id in replaced:
    try:
      await session_sharing.fan_out_session_renewal(
        session,
        {
          "oldSessionId": old_session_id,
          "newSessionId": session_id,
          "consentExpires": consent_expires_at,
          "excludeConnectionId": pending["id"],
          "sessionAccounts": receipt["accounts"],
        },
      )
    except Exception as renewal_error:
      log.error("[enable-banking] Failed to carry renewed session to siblings", connectionId=pending["id"], message=str(renewal_error))  # noqa: TRY400

  await supersede.finish_bank_supersession(
    session,
    {
      "companyId": updated["company_id"],
      "userId": user_id,
      "newConnectionId": updated["id"],
      "bankName": updated["bank_name"],
      "newSessionId": session_id,
    },
    receipt["superseded"],
  )
  old = receipt["old_session_id"]
  if old and old != session_id and not any(row.get("session_id") == old for row in receipt["superseded"]):
    try:
      await session_revocation.revoke_unused_session(session, old)
    except Exception:
      log.warning("previous callback consent cleanup was not confirmed", connectionId=updated["id"])

  # Audit trail: the PSD2 consent was exchanged and the account metadata stored (ASVS V16).
  await _emit(
    session,
    BankConnectionConsentGranted(
      connection_id=updated["id"],
      bank_name=updated.get("bank_name"),
      account_count=len(accounts),
      consent_expires_at=consent_expires_at,
      user_id=updated["user_id"],
      company_id=updated["company_id"],
    ),
    "bank_connection.consent_granted",
    updated["id"],
  )
  await session.commit()
  return f"/settings/banking?select_accounts={updated['id']}"


async def cleanup_failed_finalize(session: AsyncSession, pending: Mapping[str, Any], oauth_state: str) -> str:
  """After finalize_connection raised: a fresh connect (prior status 'pending') is deleted; a reconnect row is kept
  and marked 'error' so the user keeps the renew affordance. Returns the error redirect target."""
  try:
    async with session.begin_nested():
      if pending["status"] == "pending":
        await session.execute(
          text("DELETE FROM bank_connections WHERE id = :id AND company_id = :c AND oauth_state = :s AND status = 'pending'"),
          {"id": pending["id"], "c": pending["company_id"], "s": oauth_state},
        )
      else:
        await session.execute(
          text("""UPDATE bank_connections SET status = 'error', error_message = :m, oauth_state = NULL
                   WHERE id = :id AND company_id = :c AND oauth_state = :s AND status IN ('pending','expired','error')"""),
          {"m": FINALIZE_FAILED_MESSAGE, "id": pending["id"], "c": pending["company_id"], "s": oauth_state},
        )
    await session.commit()
  except Exception as cleanup_error:
    log.error("[enable-banking] Callback cleanup failed", cleanupError=str(cleanup_error))  # noqa: TRY400
  params = [("bank_error", FINALIZE_FAILED_MESSAGE)]
  if pending.get("bank_name"):
    params.append(("bank_name", pending["bank_name"]))
  return f"/settings/banking?{form_encode(params)}"
