# ruff: noqa: E501 (the Swedish messages stay on one line, verbatim from the TS)
"""The Skatteverket API client (src/extensions/general/skatteverket/lib/api-client.ts): token refresh, gateway headers, the
4 requests per second limit, one audit row per outbound call, and the mapping of refusals to SkatteverketAuthError.

Two credentials. 'user' is a person's BankID OAuth token (a refresh chain of about an hour per step); 'system' is the
platform's own Client Credentials token (organisation certificate), authorized per company through an ombud grant at
Skatteverket and never brokered through the connector.

A response is read whole before it is answered, so `response.text` and `response.json()` are ready, and a body that never
arrives is an unanswered call."""

import asyncio
import re
import ssl
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from api.common import fetch as fetch_module
from api.common.abort import AbortSignal
from api.common.fetch_with_timeout import is_timeout_error
from api.common.js_json import js_stringify, json_parse
from api.common.logger import create_logger
from api.common.require_https import require_https_url
from api.common.structured_errors import get_error_entry
from api.mcp.service import CONNECTOR_UPSTREAM_AUTH_HEADER, CONNECTOR_UPSTREAM_CONTENT_TYPE_HEADER, connector_headers, skatteverket_connector_mode
from api.mcp.skatteverket_oauth import is_skv_dead_refresh_token_error
from api.settings import settings
from api.skatteverket import oauth, token_store
from api.skatteverket.audit import SkvAuditActor, SkvAuditOutcome, write_skatteverket_audit
from api.skatteverket.auth_error import SkatteverketAuthError, StoredTokenVersion, TokenRow, is_apigw_client_refusal
from api.skatteverket.connector_mode import base_url_to_service, parse_connector_code
from api.skatteverket.session_lifetime import SKV_MAX_REFRESH_COUNT, SKV_REFRESH_TOKEN_OBSERVED_LIFETIME_MS
from api.skatteverket.system_auth.config import get_system_api_gw_credentials
from api.skatteverket.system_auth.token_provider import get_system_access_token, invalidate_system_token
from api.skatteverket.token_store import SkatteverketTokens, StoredSkatteverketTokens

__all__ = [
  "SYSTEM_AUTH",
  "SkatteverketAuthError",
  "SkatteverketUnavailableError",
  "SkvAuth",
  "SkvAuditTarget",
  "SkvUnauditedRegisterCall",
  "as_skv_unavailable",
  "audit_user_id_for",
  "get_skatteverket_environment",
  "is_apigw_client_refusal",
  "skv_request_with_auth",
  "skv_unavailable_answer",
  "skv_unreachable",
]

log = create_logger("skatteverket-api-client")


@dataclass(frozen=True, slots=True)
class SkvAuth:
  """'user': the stored token of this user for this company. 'system': the platform's own credentials."""

  mode: Literal["user", "system"]
  user_id: str = ""
  company_id: str = ""


SYSTEM_AUTH = SkvAuth("system")


def audit_user_id_for(auth: SkvAuth) -> str | None:
  """Who an audit row names when no person asked for the call (crons, background refreshes): the user whose token made it,
  or None on the system credentials. Never a stand-in such as the company's creator."""
  return auth.user_id if auth.mode == "user" else None


@dataclass(frozen=True, slots=True)
class SkvAuditTarget:
  """What one outbound call is recorded as in skatteverket_api_audit_log, and whom against.

  The migration and fiscal-year reset guards read the endpoint labels 'declaration/lock', 'declaration/submit' and
  'agi/submit' with outcome 'ok': those strings must never change. `ok_statuses` are the non-2xx statuses that are a
  normal answer here (404 "nothing on file"). `skv_status_of` reads Skatteverket's own status from an 'ok' answer's JSON;
  with it, or `expect_json`, a 2xx answer that is not JSON is recorded as 'skv_error'."""

  endpoint: str
  company_id: str
  user_id: str | None
  ag_registrerad_id: str | None = None
  redovisningsperiod: str | None = None
  ok_statuses: tuple[int, ...] = ()
  skv_status_of: Callable[[Any], str | None] | None = None
  expect_json: bool = False


@dataclass(frozen=True, slots=True)
class SkvUnauditedRegisterCall:
  """The platform's own call as ombud that belongs to no company (the whole register, /roller): the audit table is per
  company, so the transport logs one line instead."""

  operation: str


type SkvAudit = SkvAuditTarget | SkvUnauditedRegisterCall


@dataclass(slots=True)
class _CallTrace:
  """Facts about the outbound call, filled in as it goes. `token_version` is the stored personal token it went out with:
  a verdict about the call names it, so a flag or delete it leads to never lands on a token stored meanwhile."""

  sent: bool = False
  status: int | None = None
  correlation_id: str | None = None
  request_size_bytes: int | None = None
  token_version: StoredTokenVersion | None = None


@dataclass(frozen=True, slots=True)
class _CallRecord:
  outcome: SkvAuditOutcome
  response_status: int | None
  skv_status: str | None = None
  error_message: str | None = None


_MAX_AUDIT_ERROR_LEN = 500
_MAX_LOG_BODY_LEN = 200
_BEARER = re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/=]+", re.IGNORECASE | re.ASCII)


def _body_excerpt(response: httpx.Response) -> str | None:
  body = response.text
  if not body:
    return None
  return f"{body[:_MAX_AUDIT_ERROR_LEN]}…" if len(body) > _MAX_AUDIT_ERROR_LEN else body


def _outcome_of_response(response: httpx.Response, audit: SkvAudit) -> _CallRecord:
  ok_statuses = audit.ok_statuses if isinstance(audit, SkvAuditTarget) else ()
  if not response.is_success and response.status_code not in ok_statuses:
    return _CallRecord("skv_error", response.status_code, error_message=_body_excerpt(response))
  if isinstance(audit, SkvUnauditedRegisterCall):
    return _CallRecord("ok", response.status_code)
  if audit.skv_status_of is None and not (audit.expect_json and response.is_success):
    return _CallRecord("ok", response.status_code)
  try:
    body = json_parse(response.text)
  except (ValueError, RecursionError):
    return _CallRecord("skv_error", response.status_code, error_message="Svaret från Skatteverket var inte JSON.")
  return _CallRecord("ok", response.status_code, skv_status=audit.skv_status_of(body) if audit.skv_status_of else None)


async def _record_call(session: AsyncSession, audit: SkvAudit, auth_mode: Literal["user", "system"], trace: _CallTrace, record: _CallRecord) -> None:
  if isinstance(audit, SkvUnauditedRegisterCall):
    log.info(
      "ombud register call (no company, not in the audit table)",
      {
        "operation": audit.operation,
        "outcome": record.outcome,
        "responseStatus": record.response_status,
        "correlationId": trace.correlation_id,
      },
    )
    return
  await write_skatteverket_audit(
    session,
    SkvAuditActor(audit.company_id, audit.user_id),
    endpoint=audit.endpoint,
    auth_mode=auth_mode,
    ag_registrerad_id=audit.ag_registrerad_id,
    redovisningsperiod=audit.redovisningsperiod,
    outcome=record.outcome,
    response_status=record.response_status,
    skv_status=record.skv_status,
    request_size_bytes=trace.request_size_bytes,
    correlation_id=trace.correlation_id,
    error_message=record.error_message,
  )


def _safe_body_for_log(body: str) -> str:
  """Diagnostics are for the server log only, without bearer tokens and bounded."""
  redacted = _BEARER.sub("Bearer [REDACTED]", body)
  return f"{redacted[:_MAX_LOG_BODY_LEN]}…" if len(redacted) > _MAX_LOG_BODY_LEN else redacted


def _host_of(url: str) -> str | None:
  try:
    return urlsplit(url).netloc.rpartition("@")[2] or None
  except ValueError:
    return None


def _request_diagnostics(url: str, base_url: str, via_connector: bool) -> dict[str, str]:
  """The logger redacts a whole URL (it carries an employer identifier); keep where the call went. Through the connector the
  host is the broker's."""
  try:
    service: str = base_url_to_service(base_url)
  except ValueError:
    service = "unknown"
  return {"requestHost": _host_of(url) or "unknown", "apiService": service, "gatewayRoute": "connector" if via_connector else "direct"}


DEFAULT_API_BASE_URL = "https://api.test.skatteverket.se/momsdeklaration/v1"
TOKEN_REFRESH_MARGIN_MS = 5 * 60 * 1000
MIN_REQUEST_INTERVAL_MS = 250
REQUEST_TIMEOUT_MS = 15_000
REFRESH_RACE_RECHECK_MS = 1000
"""How long the loser of a refresh race waits before it reads the stored token again: the winner's store is in flight for a
moment after Skatteverket has rotated the token."""

_next_request_slot_at = 0.0


def _api_base_url() -> str:
  return settings.SKATTEVERKET_API_BASE_URL or DEFAULT_API_BASE_URL


def _api_gw_credentials_for(auth: SkvAuth) -> tuple[str, str]:
  """The gateway keys of one call: the system application's own pair in system mode when configured, else the shared one."""
  system = get_system_api_gw_credentials() if auth.mode == "system" else None
  if system:
    return system
  if not settings.SKATTEVERKET_APIGW_CLIENT_ID:
    raise RuntimeError("SKATTEVERKET_APIGW_CLIENT_ID is required")
  if not settings.SKATTEVERKET_APIGW_CLIENT_SECRET:
    raise RuntimeError("SKATTEVERKET_APIGW_CLIENT_SECRET is required")
  return settings.SKATTEVERKET_APIGW_CLIENT_ID, settings.SKATTEVERKET_APIGW_CLIENT_SECRET


def _is_disabled() -> bool:
  return settings.SKATTEVERKET_DISABLED.lower() in ("true", "1", "yes")


def get_skatteverket_environment() -> Literal["test", "prod"]:
  """Which Skatteverket this instance reaches. Through the connector it is the broker's environment, which this instance's
  own (unset) base URLs cannot tell: 'prod'."""
  if skatteverket_connector_mode():
    return "prod"
  base_url = (
    settings.SKATTEVERKET_API_BASE_URL
    or settings.SKATTEVERKET_AGD_INLAMNING_API_BASE_URL
    or settings.SKATTEVERKET_SKATTEKONTO_API_BASE_URL
    or DEFAULT_API_BASE_URL
  )
  return "test" if "api.test.skatteverket.se" in base_url else "prod"


def _now_ms() -> float:
  return time.time() * 1000


async def _enforce_rate_limit() -> None:
  """Each caller reserves the first free slot, 250 ms after the previous reservation, and waits for it."""
  global _next_request_slot_at
  now = _now_ms()
  slot = max(now, _next_request_slot_at)
  _next_request_slot_at = slot + MIN_REQUEST_INTERVAL_MS
  if slot > now:
    await asyncio.sleep((slot - now) / 1000)


# ── The stored token ──────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _ValidToken:
  access_token: str
  version: StoredTokenVersion


# Coalesces refreshes in this process: Skatteverket rotates the refresh token on first use, so a second call with the same
# one would fail. Races between processes are settled by the re-read before a refresh and in the dead-token path after it.
_refresh_in_flight: dict[tuple[str, str], asyncio.Future[_ValidToken]] = {}


def _not_connected() -> SkatteverketAuthError:
  return SkatteverketAuthError("Inte ansluten till Skatteverket. Anslut med BankID först.", "NOT_CONNECTED")


def _token_verdict(
  message: str, code: Literal["SESSION_EXPIRED", "REFRESH_EXHAUSTED"], user_id: str, tokens: StoredSkatteverketTokens
) -> SkatteverketAuthError:
  """A terminal verdict about the stored token itself, naming its row."""
  err = SkatteverketAuthError(message, code)
  err.token_row = TokenRow(user_id, tokens.version)
  return err


def _still_valid(tokens: StoredSkatteverketTokens) -> bool:
  return tokens.expires_at > _now_ms() + TOKEN_REFRESH_MARGIN_MS


async def _token_stored_meanwhile(session: AsyncSession, user_id: str, company_id: str, used: StoredSkatteverketTokens) -> StoredSkatteverketTokens | None:
  """The token another process stored while this one was refreshing `used`, or None. Read at once, and once more after a
  moment, unless nothing can be in flight: a row still holding `used` stored longer ago than a refresh token has ever been
  seen working cannot have been refreshed by anyone (a session left overnight, the common case)."""
  for wait_ms in (0, REFRESH_RACE_RECHECK_MS):
    if wait_ms:
      await asyncio.sleep(wait_ms / 1000)
    try:
      stored = await token_store.get_tokens(session, user_id, company_id)
    except Exception as err:
      # The second look is a courtesy to a race: the verdict on the token this process used stands.
      log.warn("stored Skatteverket token could not be read again after a dead refresh", {"userId": user_id, "companyId": company_id, "reason": str(err)})
      return None
    if stored and stored.row_id != used.row_id and _still_valid(stored):
      return stored
    if stored and stored.row_id == used.row_id and _now_ms() - stored.stored_at >= SKV_REFRESH_TOKEN_OBSERVED_LIFETIME_MS:
      return None
  return None


async def _get_valid_token(session: AsyncSession, user_id: str, company_id: str) -> _ValidToken:
  """A usable access token, refreshed when needed, with the stored token it came from."""
  tokens = await token_store.get_tokens(session, user_id, company_id)
  if tokens is None:
    raise _not_connected()
  if _still_valid(tokens):
    return _ValidToken(tokens.access_token, tokens.version)
  key = (user_id, company_id)
  in_flight = _refresh_in_flight.get(key)
  if in_flight is not None and in_flight.get_loop() is asyncio.get_running_loop():
    return await asyncio.shield(in_flight)
  # A task of its own, so a caller that is cancelled mid-refresh cannot lose the rotated token before it is stored.
  flight = asyncio.ensure_future(_refresh_token_for_user(session, user_id, company_id))
  _refresh_in_flight[key] = flight
  try:
    return await asyncio.shield(flight)
  finally:
    if _refresh_in_flight.get(key) is flight:
      del _refresh_in_flight[key]


def _is_dead_refresh_token(message: str) -> bool:
  """Skatteverket's own dialects, and the broker's: CONNECTOR_SKV_REFRESH_DEAD is its classification of the same, and 404
  CONNECTOR_NOT_OWNED means its ledger no longer vouches for the token. Its generic 502 stays a raw error: a transient
  outage must not flag the row for reconnect (#1155)."""
  return (
    is_skv_dead_refresh_token_error(message)
    or "CONNECTOR_SKV_REFRESH_DEAD" in message
    or (re.search(r"\b404\b", message, re.ASCII) is not None and "CONNECTOR_NOT_OWNED" in message)
  )


async def _refresh_token_for_user(session: AsyncSession, user_id: str, company_id: str) -> _ValidToken:
  # Read again inside the critical section: another process may have refreshed while this one waited.
  tokens = await token_store.get_tokens(session, user_id, company_id)
  if tokens is None:
    raise _not_connected()
  if _still_valid(tokens):
    return _ValidToken(tokens.access_token, tokens.version)
  if not tokens.refresh_token:
    raise _token_verdict("Sessionen har gått ut. Logga in med BankID igen.", "SESSION_EXPIRED", user_id, tokens)
  if tokens.refresh_count >= SKV_MAX_REFRESH_COUNT:
    raise _token_verdict("Maximalt antal förnyelser uppnått. Logga in med BankID igen.", "REFRESH_EXHAUSTED", user_id, tokens)
  try:
    refreshed = await oauth.refresh_access_token(tokens.refresh_token, tokens.refresh_count)
  except Exception as err:
    # Refresh tokens live about an hour, so any daily job finds a dead one: ordinary session expiry, not a runtime error.
    if not _is_dead_refresh_token(str(err)):
      raise
    # A dead token is also what the loser of a race between two jobs sees: use the token the winner stored.
    stored = await _token_stored_meanwhile(session, user_id, company_id, tokens)
    if stored:
      return _ValidToken(stored.access_token, stored.version)
    raise _token_verdict("Sessionen har gått ut. Logga in med BankID igen.", "SESSION_EXPIRED", user_id, tokens) from err
  updated = SkatteverketTokens(refreshed.access_token, refreshed.refresh_token, refreshed.expires_at, refreshed.refresh_count, tokens.scope)
  row_id = await token_store.store_tokens(session, user_id, updated, company_id)
  return _ValidToken(updated.access_token, StoredTokenVersion(row_id, updated.refresh_count))


# ── Refusals ──────────────────────────────────────────────────────────────────────────────────────────────────────


def _is_apigw_scope_contract_error(body: str) -> bool:
  """The gateway's "The required scopes are not authorized". Two misconfigurations give this one body: our gateway client
  has no subscription for the API, or the token lacks the scope it requires. The gateway does not say which, so the
  message names both, and the code is ACCESS_DENIED: not a reconsent code, or a successful reconnect would flag the row
  again at once (#1155). Ruled out before _is_token_scope_rejection, whose wording it resembles."""
  return re.search(r"required scopes?\s+are\s+not\s+authorized", body, re.IGNORECASE) is not None


def _api_hint_from_url(url: str) -> str:
  """The API segment of a Skatteverket URL, for messages that have to say which service refused."""
  try:
    parts = [part for part in urlsplit(url).path.split("/") if part]
  except ValueError:
    return url
  return "/".join(parts[:3]) if parts else url


def _apigw_or_scope_message(url: str) -> str:
  return f'Skatteverket nekade anropet till tjänsten "{_api_hint_from_url(url)}". Två saker ger samma svar: APIGW-klienten (SKATTEVERKET_APIGW_CLIENT_ID) saknar prenumeration på tjänsten, eller så saknar anslutningen det scope tjänsten kräver. Kontrollera båda i Utvecklarportalen: prenumerationen på API:et, och att applikationens scope-lista täcker det. Om ett scope har lagts till behöver du koppla bort och ansluta igen via Inställningar → Kopplingar → Skatteverket för att få en ny token.'


def _connector_gateway_message(url: str, connect_base_url: str) -> str:
  """The gateway client and its subscriptions belong to the connector's operator, so the message names whom to contact
  instead of settings this instance does not have."""
  return f'Skatteverkets API-gateway nekade anropet till tjänsten "{_api_hint_from_url(url)}" via connectorn. Felet ligger hos connectorns operatör ({_host_of(connect_base_url) or connect_base_url}), i gateway-prenumerationen eller scope-listan, inte på din instans: kontakta operatören. Anslutningsläget syns på /api/connector/status.'


def _is_apigw_client_refusal_response(body: str, www_authenticate: str) -> bool:
  """The gateway's Client ID Enforcement refusing the APIGW client itself. It runs before the bearer is looked at, so the
  answer is the same for every company and token: never retried per declaration, never shown to a customer as a to-do."""
  return (
    re.search(r"client-id-enforcement", www_authenticate, re.IGNORECASE) is not None
    or re.search(r"invalid client id or secret", body, re.IGNORECASE) is not None
  )


def _apigw_client_message(url: str, connect_base_url: str | None) -> str:
  if connect_base_url:
    return _connector_gateway_message(url, connect_base_url)
  return f'Skatteverkets API-gateway nekade anropet till "{_api_hint_from_url(url)}". Kontrollera att din APIGW-klient (SKATTEVERKET_APIGW_CLIENT_ID) har prenumeration på denna tjänst i Utvecklarportalen.'


def _is_token_scope_rejection(body: str) -> bool:
  """The stored token predates a scope the service requires: OAuth's invalid_scope, or the sentence of the AGI service
  description (v1.7, 4.1.2.2)."""
  return re.search(r"invalid_scope", body, re.IGNORECASE) is not None or (
    re.search(r"required scope\s+\S+\s+has been requested", body, re.IGNORECASE) is not None
  )


_MISSING_SCOPE_MESSAGE = 'Anslutningen mot Skatteverket saknar nödvändig behörighet för denna tjänst. Koppla bort och anslut igen via Inställningar → Kopplingar → Skatteverket för att förnya tokenen med rätt scope.'


async def skv_request_with_auth(
  session: AsyncSession,
  auth: SkvAuth,
  method: str,
  path: str,
  audit: SkvAudit,
  body: Any = None,
  *,
  base_url: str | None = None,
  content_type: str | None = None,
  accept: str | None = None,
) -> httpx.Response:
  """Make an authenticated request to Skatteverket and write exactly one audit row for it (product decision D4: every
  outbound call, reads included). `body` None sends none; a string goes as it is, anything else as JSON.

  The outcome recorded: 2xx or an ok status 'ok', another response 'skv_error', a refusal mapped to SkatteverketAuthError
  'auth_error', a network failure or timeout 'internal_error'. A call that never left (kill switch, no token) writes no
  row. No answer at all raises SkatteverketUnavailableError."""
  trace = _CallTrace()
  try:
    response = await _send(session, auth, method, path, body, trace, base_url=base_url, content_type=content_type, accept=accept)
  except Exception as err:
    if auth.mode == "user" and isinstance(err, SkatteverketAuthError):
      # A refresh verdict names the token it refreshed, a verdict on the call the one it was made with.
      err.token_row = TokenRow(auth.user_id, (err.token_row.version if err.token_row else None) or trace.token_version)
    thrown = _with_fetch_fault_named(err, audit)
    if trace.sent:
      outcome: SkvAuditOutcome = "auth_error" if isinstance(thrown, SkatteverketAuthError) else "internal_error"
      await _record_call(session, audit, auth.mode, trace, _CallRecord(outcome, trace.status, error_message=str(thrown)))
    answer = as_skv_unavailable(thrown)
    if answer is err:
      raise
    raise answer from err
  await _record_call(session, audit, auth.mode, trace, _outcome_of_response(response, audit))
  return response


async def _send(
  session: AsyncSession,
  auth: SkvAuth,
  method: str,
  path: str,
  body: Any,
  trace: _CallTrace,
  *,
  base_url: str | None,
  content_type: str | None,
  accept: str | None,
) -> httpx.Response:
  if _is_disabled():
    raise SkatteverketAuthError("Skatteverket-integrationen är tillfälligt avstängd. Kontakta support.", "ACCESS_DENIED")

  if auth.mode == "user":
    valid = await _get_valid_token(session, auth.user_id, auth.company_id)
    access_token, trace.token_version = valid.access_token, valid.version
  else:
    try:
      access_token = await get_system_access_token()
    except Exception as err:
      raise SkatteverketAuthError(str(err), "SYSTEM_AUTH_FAILED") from err

  await _enforce_rate_limit()

  connector = skatteverket_connector_mode(auth.company_id) if auth.mode == "user" else None
  effective_base = base_url or _api_base_url()
  headers: dict[str, str] = {}
  if connector:
    url = f"{connector['baseUrl']}/api/{base_url_to_service(effective_base)}{path}"
    headers |= connector_headers(key=connector["key"])
    headers[CONNECTOR_UPSTREAM_AUTH_HEADER] = f"Bearer {access_token}"
  else:
    # Fail closed on a plaintext base URL: the bearer, the gateway secret and the filing itself ride in this request.
    url = f"{require_https_url(effective_base, 'Skatteverket API base URL (SKATTEVERKET_*_API_BASE_URL)')}{path}"
    client_id, client_secret = _api_gw_credentials_for(auth)
    trace.correlation_id = str(uuid.uuid4())
    headers = {
      "Authorization": f"Bearer {access_token}",
      "Client_Id": client_id,
      "Client_Secret": client_secret,
      "skv_client_correlation_id": trace.correlation_id,
    }
  if accept:
    headers["Accept"] = accept
  # A named content type goes out even without a body: Ombudshantering answers a GET without it with 400, while the other
  # services never asked for it, and Skatteverket warns that headers outside a service's list can block a call.
  sent_type = content_type or ("application/json" if body is not None else None)
  if sent_type:
    headers["Content-Type"] = sent_type
    if connector:
      headers[CONNECTOR_UPSTREAM_CONTENT_TYPE_HEADER] = sent_type
  serialized = None if body is None else body if isinstance(body, str) else js_stringify(body)

  trace.request_size_bytes = None if serialized is None else len(serialized.encode())
  trace.sent = True
  response = await fetch_module.fetch(
    url,
    {
      "method": method,
      "headers": headers,
      "body": serialized,
      "signal": AbortSignal.timeout(REQUEST_TIMEOUT_MS),
      # A 307/308 would resend the bearer and the gateway secret (or the connector key) to the redirect target.
      "redirect": "error",
    },
  )
  trace.status = response.status_code
  await response.aread()

  # The broker's own refusals first: read as Skatteverket's they would be misdiagnosed. A body without a CONNECTOR_* code is
  # an upstream answer passed through.
  if connector and response.status_code in (400, 401, 403, 404, 429):
    code = parse_connector_code(response.text)
    if code:
      log.warn("connector broker rejected SKV call", {"url": url, "statusCode": response.status_code, "code": code})
      if code == "CONNECTOR_RATE_LIMITED":
        raise SkatteverketAuthError("Skatteverket-connectorn är upptagen. Försök igen om en stund.", "RATE_LIMITED")
      if code == "CONNECTOR_NOT_OWNED":
        raise SkatteverketAuthError("Sessionen har gått ut. Logga in med BankID igen.", "SESSION_EXPIRED")
      raise SkatteverketAuthError(
        f'Connectorn nekade anropet ({code}). Kontrollera instansens connector-nyckel (FORTKNOX_CONNECTOR_KEY) och att abonnemanget omfattar Skatteverket. Se /api/connector/status för anslutningsläget.',
        "ACCESS_DENIED",
      )

  connect_base = connector["baseUrl"] if connector else None
  if response.status_code == 401:
    raise await _refusal_401(session, auth, response, url, effective_base, connect_base, trace)
  if response.status_code == 403:
    raise _refusal_403(auth, response, url, effective_base, connect_base)
  if response.status_code == 429:
    raise SkatteverketAuthError("Skatteverket är överbelastat eller har strypt anropen. Försök igen om en stund.", "RATE_LIMITED")
  return response


async def _refusal_401(
  session: AsyncSession, auth: SkvAuth, response: httpx.Response, url: str, effective_base: str, connect_base: str | None, trace: _CallTrace
) -> SkatteverketAuthError:
  body = response.text
  www_auth = response.headers.get("WWW-Authenticate", "")
  # Gateway hints: the body is often empty when the gateway refuses, so the headers are the only signal.
  hints = {k: v for k, v in response.headers.items() if k.lower() == "www-authenticate" or k.lower().startswith(("x-skv-", "x-amzn-", "x-api-"))}
  # Diagnostics go to the server log only; warn, since a refusal is an expected state and the error carries the signal.
  log.warn(
    "401 from Skatteverket API",
    {
      "url": url,
      **_request_diagnostics(url, effective_base, connect_base is not None),
      "statusCode": 401,
      "authMode": auth.mode,
      "body": _safe_body_for_log(body),
      "headers": hints,
    },
  )
  client_refused = _is_apigw_client_refusal_response(body, www_auth)

  if auth.mode == "system":
    # A run-level credential problem: the next call mints a fresh token, and the user token table is never touched here.
    invalidate_system_token()
    return SkatteverketAuthError(
      'Skatteverket avvisade systemautentiseringen. Kontrollera certifikatet och APIGW-prenumerationerna för systemklienten (SKATTEVERKET_SYSTEM_APIGW_CLIENT_ID).',
      "SYSTEM_AUTH_FAILED",
      "APIGW_CLIENT_REFUSED" if client_refused else None,
    )
  if client_refused:
    return SkatteverketAuthError(_apigw_client_message(url, connect_base), "ACCESS_DENIED", "APIGW_CLIENT_REFUSED")
  # The gateway's signature before the scope branch: it can come with an OAuth-shaped challenge header.
  if _is_apigw_scope_contract_error(body):
    return SkatteverketAuthError(_connector_gateway_message(url, connect_base) if connect_base else _apigw_or_scope_message(url), "ACCESS_DENIED")
  www_lower, lower = www_auth.lower(), body.lower()
  if "insufficient_scope" in www_lower or "invalid_scope" in www_lower:
    return SkatteverketAuthError(_MISSING_SCOPE_MESSAGE, "MISSING_SCOPE")
  if "revoked" in lower:
    # Terminal: the bearer and its refresh token are dead. Clear the row the call went out with, never one stored meanwhile;
    # a failed cleanup must not hide the refusal.
    try:
      await token_store.delete_tokens(session, auth.user_id, auth.company_id, trace.token_version.row_id if trace.token_version else None)
    except Exception as cleanup:
      log.error("failed to clear revoked token row", cleanup, {"userId": auth.user_id})  # noqa: TRY400 - the TS log.error
    return SkatteverketAuthError(
      'Skatteverket har återkallat anslutningen. Detta händer t.ex. om BankID-sessionen avslutats eller om en ny anslutning gjorts från en annan enhet. Anslut igen med BankID för att fortsätta.',
      "TOKEN_REVOKED",
    )
  if any(word in lower for word in ("client_id", "client id", "subscription", "not subscribed", "apigw", "api key", "consumer")):
    return SkatteverketAuthError(_apigw_client_message(url, connect_base), "ACCESS_DENIED")
  if not body:
    # The bearer was just refreshed, so an empty 401 is almost always the gateway: "log in again" would be a dead end.
    if connect_base:
      return SkatteverketAuthError(_connector_gateway_message(url, connect_base), "ACCESS_DENIED")
    return SkatteverketAuthError(
      f'Skatteverkets API-gateway nekade anropet utan motivering. Trolig orsak: APIGW-klienten (SKATTEVERKET_APIGW_CLIENT_ID) har inte prenumeration på tjänsten "{_api_hint_from_url(url)}" i Utvecklarportalen, eller den lagrade tokenen saknar rätt scope. Kontrollera prenumerationen, koppla annars bort och anslut igen via Inställningar → Kopplingar → Skatteverket.',
      "ACCESS_DENIED",
    )
  return SkatteverketAuthError("Sessionen har gått ut. Logga in med BankID igen.", "SESSION_EXPIRED")


def _refusal_403(auth: SkvAuth, response: httpx.Response, url: str, effective_base: str, connect_base: str | None) -> SkatteverketAuthError:
  body = response.text
  log.warn(
    "403 from Skatteverket API",
    {
      "url": url,
      **_request_diagnostics(url, effective_base, connect_base is not None),
      "statusCode": 403,
      "authMode": auth.mode,
      "body": _safe_body_for_log(body),
    },
  )
  if auth.mode == "system":
    if _is_apigw_scope_contract_error(body):
      return SkatteverketAuthError(
        f'Skatteverket nekade systemanropet till tjänsten "{_api_hint_from_url(url)}": antingen saknar APIGW-klienten (SKATTEVERKET_APIGW_CLIENT_ID) prenumeration på tjänsten, eller så täcker inte SKATTEVERKET_SYSTEM_SCOPES det scope tjänsten kräver.',
        "SYSTEM_AUTH_FAILED",
      )
    if _is_token_scope_rejection(body):
      return SkatteverketAuthError(
        "Systemtokenens scope räcker inte för denna tjänst. Kontrollera SKATTEVERKET_SYSTEM_SCOPES mot tjänstens krav.", "SYSTEM_AUTH_FAILED"
      )
    # With valid system credentials this is about the company: other companies in the same run are unaffected.
    return SkatteverketAuthError(
      "Företaget har inte gett Fortknox behörighet hos Skatteverket, eller så har behörigheten återkallats i Ombud och behörigheter.",
      "OMBUD_GRANT_MISSING",
    )
  if _is_apigw_scope_contract_error(body):
    return SkatteverketAuthError(_connector_gateway_message(url, connect_base) if connect_base else _apigw_or_scope_message(url), "ACCESS_DENIED")
  if _is_token_scope_rejection(body):
    return SkatteverketAuthError(_MISSING_SCOPE_MESSAGE, "MISSING_SCOPE")
  if "Behörighet" in body or "behörighet" in body or re.search(r"auktorisation saknas", body, re.IGNORECASE):
    # The person who logged in lacks Skatteverket's authorization for this company (skattekonto felkod 6).
    return SkatteverketAuthError(
      "Du har inte behörighet att agera för detta företag hos Skatteverket. Kontrollera att du är registrerad som firmatecknare eller deklarationsombud.",
      "BEHORIGHET_SAKNAS",
    )
  return SkatteverketAuthError("Åtkomst nekad av Skatteverket (403). Kontakta support om problemet kvarstår.", "ACCESS_DENIED")


# ── No answer ─────────────────────────────────────────────────────────────────────────────────────────────────────

_FETCH_FAULT_CODES = {
  "ENOTFOUND",
  "UNABLE_TO_VERIFY_LEAF_SIGNATURE",
  "UNABLE_TO_GET_ISSUER_CERT",
  "UNABLE_TO_GET_ISSUER_CERT_LOCALLY",
  "SELF_SIGNED_CERT_IN_CHAIN",
  "DEPTH_ZERO_SELF_SIGNED_CERT",
  "ERR_TLS_CERT_ALTNAME_INVALID",
}
# OpenSSL's X509_V_ERR_* codes by the name Node gives them; any other verification failure is a CERT_* fault too.
_VERIFY_CODES = {
  2: "UNABLE_TO_GET_ISSUER_CERT",
  10: "CERT_HAS_EXPIRED",
  18: "DEPTH_ZERO_SELF_SIGNED_CERT",
  19: "SELF_SIGNED_CERT_IN_CHAIN",
  20: "UNABLE_TO_GET_ISSUER_CERT_LOCALLY",
  21: "UNABLE_TO_VERIFY_LEAF_SIGNATURE",
  62: "ERR_TLS_CERT_ALTNAME_INVALID",
}


def _is_failed_fetch(err: BaseException) -> bool:
  """The platform's failed fetch: a TypeError('fetch failed') as Node raised it, or httpx's transport errors."""
  if isinstance(err, httpx.UnsupportedProtocol):
    return False
  return isinstance(err, httpx.TransportError) or (isinstance(err, TypeError) and str(err) == "fetch failed")


def _skv_fetch_fault(err: BaseException) -> str | None:
  """The cause of a failed fetch when waiting does not cure it (a mistyped base URL, a gateway that redirects, a certificate
  the runtime refuses), else None: a refused or reset connection, a lookup that did not answer, an unknown cause."""
  if not _is_failed_fetch(err):
    return None
  seen: set[int] = set()
  cause: BaseException | None = err.__cause__ or err.__context__
  while cause is not None and id(cause) not in seen:
    seen.add(id(cause))
    if isinstance(cause, ssl.SSLCertVerificationError):
      return _VERIFY_CODES.get(cause.verify_code, f"CERT_{cause.verify_code}")
    if type(cause).__name__ == "gaierror" and isinstance(cause, OSError):
      # EAI_NONAME and EAI_NODATA are "no such host"; EAI_AGAIN is a lookup that did not answer.
      return "ENOTFOUND" if cause.errno in (-2, -5, 8) else None
    code = getattr(cause, "code", None)
    if isinstance(code, str) and (code in _FETCH_FAULT_CODES or code.startswith("CERT_")):
      return code
    if str(cause) == "unexpected redirect":
      return "unexpected redirect"
    cause = cause.__cause__ or cause.__context__
  return None


def _with_fetch_fault_named(err: Exception, audit: SkvAudit) -> Exception:
  """A failed fetch _skv_fetch_fault names, with the cause in the message and one error-level log line: "fetch failed" would
  otherwise read as transient to everyone who matches the words. Anything else as it was raised."""
  fault = _skv_fetch_fault(err)
  if fault is None:
    return err
  endpoint = audit.operation if isinstance(audit, SkvUnauditedRegisterCall) else audit.endpoint
  log.error("Skatteverket call failed without an answer, for a cause waiting does not cure", {"endpoint": endpoint, "cause": fault})
  named = RuntimeError(f"Skatteverket call failed without an answer ({fault}): check the Skatteverket base URL and the network path to it.")
  named.__cause__ = err
  return named


SKV_UNAVAILABLE_CODE = "SKATTEVERKET_UNAVAILABLE"


def skv_unavailable_answer() -> dict[str, Any]:
  """The one answer every door gives when Skatteverket did not answer: the registry's SKATTEVERKET_UNAVAILABLE."""
  entry = get_error_entry(SKV_UNAVAILABLE_CODE)
  if entry is None:
    raise RuntimeError(f"{SKV_UNAVAILABLE_CODE} is missing from the structured-errors registry")
  return {
    "code": SKV_UNAVAILABLE_CODE,
    "httpStatus": entry.http_status,
    "retryable": entry.retryable is True,
    "messageSv": entry.message_sv,
    "messageEn": entry.message_en,
    **({"remediation": entry.remediation} if entry.remediation else {}),
  }


class SkatteverketUnavailableError(Exception):
  """Skatteverket gave no answer: the call's timeout ran out, or no connection. `code` is the registry code, so a door with
  no branch of its own still answers SKATTEVERKET_UNAVAILABLE."""

  name = "SkatteverketUnavailableError"
  code = SKV_UNAVAILABLE_CODE

  def __init__(self, cause: BaseException | None = None) -> None:
    super().__init__(skv_unavailable_answer()["messageEn"])
    self.__cause__ = cause


def as_skv_unavailable(err: Exception) -> Exception:
  """A platform no-answer as SkatteverketUnavailableError; anything else as it was raised."""
  no_answer = is_timeout_error(err) or (_is_failed_fetch(err) and _skv_fetch_fault(err) is None)
  return SkatteverketUnavailableError(err) if no_answer else err


def skv_unreachable(err: object) -> bool:
  """Whether a failed Skatteverket call got no answer at all, the one test every door that words a failure asks."""
  return isinstance(err, SkatteverketUnavailableError)
