"""Enable Banking API client (port of src/extensions/general/enable-banking/lib/api-client.ts: the session calls ported
early by banking.api.01, ASPSPs and authorization by banking.api.03, balances, transactions and the conversion to the
ledger's shape with banking.api.04).

Requests go to Enable Banking directly with the app's JWT, or through the hosted Accounted Connect proxy when the
instance has no credentials of its own (lib/connect, owned by mcp: stubs until it lands).
"""

import asyncio
import json
import math
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Any, Literal
from urllib.parse import quote_plus, urlencode

import httpx
import structlog

from api.common import fetch as fetch_module
from api.common.dates import bank_booking_day, today_iso_stockholm
from api.common.js_json import js_number
from api.common.js_number import js_parse_float
from api.common.zod import js_trim
from api.mcp import service as connect
from api.open_banking.account_currency import usable_currency
from api.open_banking.history_window import DAY_MS, date_from_days_before, history_window_days, iso_day, parse_utc_day
from api.open_banking.psu_headers import is_psu_header_refusal
from api.open_banking.transaction_label import derive_transaction_label
from api.settings import settings
from api.transactions.external_id import FALLBACK_DESCRIPTION

log = structlog.get_logger("enable-banking")

FETCH_TIMEOUT_S = 15
MAX_RETRIES = 2
RETRY_DELAY_S = 1.0
INLINE_RETRY_AFTER_MAX_MS = 5000
RETRY_AFTER_MAX_MS = 24 * 60 * 60 * 1000

# User-visible connection error texts (bank_connections.error_message).
REAUTH_REQUIRED_MESSAGE = "Bankanslutningen har löpt ut. Förnya anslutningen för att fortsätta synka."
SYNC_FAILED_MESSAGE = "Banksynkningen misslyckades. Försök igen, eller förnya anslutningen om felet kvarstår."
BANK_UNAVAILABLE_MESSAGE = "Banken svarade inte just nu (tillfälligt fel hos banken). Försök igen om en stund. Anslutningen behöver inte förnyas."
PROVIDER_CREDENTIALS_REFUSED_MESSAGE = "Bankleverantören släppte inte in oss just nu. Försök igen om en stund. Anslutningen behöver inte förnyas."
CONNECTOR_UNAVAILABLE_MESSAGE = "Synkningen via Accounted Connect misslyckades tillfälligt. Försök igen om en stund. Anslutningen behöver inte förnyas."

# A 401/403 body naming one of these (case and punctuation folded) means the session is gone for good.
_SESSION_DEAD_NEEDLES = (
  "CLOSEDSESSION",
  "SESSIONCLOSED",
  "SESSIONISCLOSED",
  "SESSIONEXPIRED",
  "EXPIREDSESSION",
  "INVALIDSESSION",
  "SESSIONNOTFOUND",
  "WRONGSESSIONSTATUS",
)
_SESSION_DEAD_STATUSES = frozenset({"CANCELLED", "CLOSED", "EXPIRED", "INVALID", "REJECTED", "REVOKED"})
_SESSION_ALIVE_STATUSES = frozenset({"AUTHORIZED", "VALID", "ACTIVE"})

type SessionHealth = Literal["alive", "dead", "unknown"]


class SessionExpiredError(Exception):
  """A transactions fetch failed because the PSD2 session is dead (closed/expired/invalid): the sync flips the
  connection to 'expired' and prompts re-authorization. Carries the status and raw body for logging."""

  def __init__(self, status: int, body: str) -> None:
    super().__init__(f"Bank session expired ({status}): {body}")
    self.status = status
    self.body = body


class ProviderCredentialError(Exception):
  """Enable Banking (or the connector in front of it) refused OUR credentials: a 401/403 that names no session
  (is_credential_rejection). Not a dead consent and not a bank problem: the row is left exactly as it is and the caller
  answers "try again later". `body` is for the server log only."""

  def __init__(self, status: int, body: str) -> None:
    super().__init__(f"Enable Banking refused the application credentials ({status})")
    self.status = status
    self.body = body


class AspspUnavailableError(Exception):
  """The ASPSP rejected the transactions request and narrowing the history window is not the answer
  ('window-already-accepted', 'ladder-exhausted') or it answered 429 ('rate-limited', with `rate_limit`
  {dailyQuota, retryAfterSeconds?} sizing the cooldown). Retryable: no status flip, no renewal advice."""

  def __init__(self, status: int, body: str, reason: str, date_from: str | None, rate_limit: dict[str, Any] | None = None) -> None:
    super().__init__(f"Failed to get transactions ({status}), bank unavailable [{reason}]: {body}")
    self.status = status
    self.body = body
    self.reason = reason
    self.date_from = date_from
    self.rate_limit = rate_limit


class ConnectorSyncError(Exception):
  """The connector hop itself failed (error envelope other than a dead session, timeout, unreachable, or a 200
  failing the wire contract). Says nothing about the PSD2 session: retryable like AspspUnavailableError. `body` is
  never in the message or a log line (it can carry transaction and personal data)."""

  def __init__(self, status: int | None, code: str, body: str, issues: list[str] | None = None) -> None:
    if code == "CONNECTOR_BAD_SHAPE":
      message = f"Connector bank sync answered with an unexpected shape: {'; '.join(issues or []) or 'no issues reported'}"
    else:
      message = f"Connector bank sync failed ({status if status is not None else 'no response'} {code})"
    super().__init__(message)
    self.status = status
    self.code = code
    self.body = body
    self.issues = issues


def _now_ms() -> float:
  return datetime.now(UTC).timestamp() * 1000


def _parse_ms(value: str) -> float | None:
  try:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
  except ValueError:
    return None
  if parsed.tzinfo is None:
    parsed = parsed.replace(tzinfo=UTC)
  return parsed.timestamp() * 1000


def is_consent_expiring_soon(expires_at: str | None, now_ms: float | None = None) -> bool:
  """Whether the consent expires within 7 days."""
  if not expires_at:
    return False
  expiry = _parse_ms(expires_at)
  if expiry is None:
    return False
  return expiry <= (now_ms if now_ms is not None else _now_ms()) + 7 * 24 * 60 * 60 * 1000


def get_days_until_expiry(expires_at: str | None, now_ms: float | None = None) -> int | None:
  """Whole days until the consent expires (rounded up), never below 0."""
  if not expires_at:
    return None
  expiry = _parse_ms(expires_at)
  if expiry is None:
    return 0  # Math.max(0, NaN) is NaN in the TS; an unparseable expiry never reaches here from the database
  return max(0, math.ceil((expiry - (now_ms if now_ms is not None else _now_ms())) / (1000 * 60 * 60 * 24)))


def bank_rate_limited(status: int, retry_after: str | None, body: str, active_date_from: str | None) -> AspspUnavailableError:
  """The error every transaction fetch path raises on a 429 (direct, and the connector relaying the bank's)."""
  retry_after_ms = parse_retry_after(retry_after)
  rate_limit: dict[str, Any] = {"dailyQuota": is_quota_limit(body)}
  if retry_after_ms is not None and retry_after_ms > 0:
    rate_limit["retryAfterSeconds"] = math.ceil(retry_after_ms / 1000)
  return AspspUnavailableError(status, body, "rate-limited", active_date_from, rate_limit)


def api_base_url() -> str:
  """ENABLE_BANKING_API_URL_PRODUCTION, else ENABLE_BANKING_API_URL, else production."""
  return settings.ENABLE_BANKING_API_URL_PRODUCTION or settings.ENABLE_BANKING_API_URL or "https://api.enablebanking.com"


def is_session_expired_response(status: int, body: str) -> bool:
  if status not in (401, 403):
    return False
  normalized = re.sub(r"[^A-Z0-9]", "", body.upper())
  return any(needle in normalized for needle in _SESSION_DEAD_NEEDLES)


def is_credential_rejection(status: int, body: str) -> bool:
  """isCredentialRejection: a 401/403 WITHOUT a session-dead signal in the body, which is how Enable Banking answers when
  the application itself is no longer let in. It says nothing about any PSD2 session."""
  return status in (401, 403) and not is_session_expired_response(status, body)


def parse_retry_after(header: str | None, now_ms: float | None = None) -> float | None:
  """A Retry-After header (delta-seconds or an HTTP date) as milliseconds, None when absent, unparseable or over a
  day."""
  value = (header or "").strip()
  if not value:
    return None
  if re.fullmatch(r"\d+", value):
    delay = int(value) * 1000.0
  else:
    if not re.search(r"[a-z]{3}", value, re.IGNORECASE):
      return None
    try:
      at = parsedate_to_datetime(value)
    except (TypeError, ValueError):
      return None
    if at.tzinfo is None:
      at = at.replace(tzinfo=UTC)
    now = now_ms if now_ms is not None else datetime.now(UTC).timestamp() * 1000
    delay = max(0.0, at.timestamp() * 1000 - now)
  return delay if delay <= RETRY_AFTER_MAX_MS else None


def is_quota_limit(body: str) -> bool:
  return bool(re.search(r"daily limit", body, re.IGNORECASE)) or "ASPSP_RATE_LIMIT_EXCEEDED" in body


async def authenticated_fetch(endpoint: str, init: fetch_module.FetchInit | None = None) -> httpx.Response:
  connector = connect.bank_connector_mode()
  url = f"{connector['baseUrl']}{endpoint}" if connector else f"{api_base_url()}{endpoint}"
  authorization = f"Bearer {connector['key']}" if connector else connect.get_authorization_header()
  init = dict(init or {})
  headers = {"Authorization": authorization, "Content-Type": "application/json", **dict(init.get("headers") or {})}
  async with asyncio.timeout(FETCH_TIMEOUT_S):
    response = await fetch_module.fetch(url, {**init, "headers": headers})  # type: ignore[typeddict-item]
    await response.aread()
  return response


async def authenticated_fetch_with_retry(endpoint: str, init: fetch_module.FetchInit | None = None) -> httpx.Response:
  """Retries a 502/503/504 and a timeout (twice, linear backoff) and waits out a short Retry-After on a 429 that is
  not a daily quota."""
  for attempt in range(MAX_RETRIES + 1):
    try:
      response = await authenticated_fetch(endpoint, init)
      if response.status_code == 429:
        body = response.text
        retry_after = parse_retry_after(response.headers.get("retry-after"))
        quota = is_quota_limit(body)
        can_wait = attempt < MAX_RETRIES and not quota and retry_after is not None and retry_after <= INLINE_RETRY_AFTER_MAX_MS
        log.warning(
          f"[enable-banking] 429 for {endpoint}: {'waiting out Retry-After' if can_wait else 'not retrying'}",
          status=429,
          retryAfterMs=retry_after,
          quota=quota,
          bodyLength=len(body),
        )
        if not can_wait:
          return response
        await asyncio.sleep((retry_after or 0) / 1000)
        continue
      if attempt < MAX_RETRIES and response.status_code in (502, 503, 504):
        log.warning(f"[enable-banking] Retrying {endpoint} (attempt {attempt + 1}/{MAX_RETRIES})", status=response.status_code)
        await asyncio.sleep(RETRY_DELAY_S * (attempt + 1))
        continue
      return response
    except TimeoutError:
      if attempt < MAX_RETRIES:
        log.warning(f"[enable-banking] Request timeout, retrying {endpoint} (attempt {attempt + 1}/{MAX_RETRIES})")
        await asyncio.sleep(RETRY_DELAY_S * (attempt + 1))
        continue
      log.error(f"[enable-banking] Request failed for {endpoint}", attempt=attempt, error="timeout", isTimeout=True)  # noqa: TRY400
      raise
    except Exception as error:
      log.error(f"[enable-banking] Request failed for {endpoint}", attempt=attempt, error=str(error), isTimeout=False)  # noqa: TRY400
      raise
  raise RuntimeError("Max retries exceeded")


async def get_session(session_id: str) -> dict[str, Any]:
  response = await authenticated_fetch_with_retry(f"/sessions/{session_id}")
  if response.status_code >= 400:
    body = response.text
    log.error("[enable-banking] getSession failed", status=response.status_code, body=body, sessionId=session_id)
    raise RuntimeError(f"Failed to get session ({response.status_code}): {body}")
  return response.json()


async def probe_session_health(session_id: str) -> SessionHealth:
  """Whether the bank still honours an AIS session: 'dead' on a session-gone refusal, a 404 or a terminal status;
  'alive' on an authorized status; 'unknown' otherwise (including any failure: the probe never expires on a
  guess)."""
  try:
    response = await authenticated_fetch_with_retry(f"/sessions/{session_id}")
    body = response.text
    if response.status_code >= 400:
      if is_session_expired_response(response.status_code, body):
        return "dead"
      if response.status_code == 404:
        return "dead"
      return "unknown"
    try:
      parsed = json.loads(body)
    except ValueError:
      return "unknown"
    status = parsed.get("status").upper() if isinstance(parsed, dict) and isinstance(parsed.get("status"), str) else None
    if status and status in _SESSION_DEAD_STATUSES:
      return "dead"
    if status and status in _SESSION_ALIVE_STATUSES:
      return "alive"
    return "unknown"
  except Exception as error:
    log.warning("[enable-banking] probeSessionHealth failed", sessionId=session_id, error=str(error))
    return "unknown"


_BBAN_SCHEMES = frozenset({"BBAN"})


def _scheme(identification: Any) -> str | None:
  scheme = identification.get("scheme_name") if isinstance(identification, dict) else None
  return scheme.upper() if isinstance(scheme, str) else None


def extract_bban(account: dict[str, Any]) -> str | None:
  """The account's BBAN (Swedish clearing + account number) if the ASPSP sent one, from the primary identifier or
  the full identifier list. Enable Banking has no top-level `bban`: it arrives as `other` with scheme BBAN."""
  account_id = account.get("account_id")
  primary = account_id.get("other") if isinstance(account_id, dict) else None
  if isinstance(primary, dict) and _scheme(primary) in _BBAN_SCHEMES and primary.get("identification"):
    return re.sub(r"\s+", "", primary["identification"])
  listed = next(
    (i for i in (account.get("all_account_ids") or []) if isinstance(i, dict) and _scheme(i) in _BBAN_SCHEMES and bool(i.get("identification"))), None
  )
  return re.sub(r"\s+", "", listed["identification"]) if listed else None


def _ok(response: httpx.Response) -> bool:
  return 200 <= response.status_code <= 299


async def create_session(code: str, connector_state: str | None = None) -> dict[str, Any]:
  """Exchange an authorization code for a PSD2 session (POST /sessions). In connector mode the signed connector state
  rides along so the proxy can bind the exchange to its pending ledger row."""
  body = {"code": code, "connector_state": connector_state} if connector_state else {"code": code}
  response = await authenticated_fetch("/sessions", {"method": "POST", "body": json.dumps(body, separators=(",", ":"))})
  if not _ok(response):
    text_ = response.text
    log.error(
      "[enable-banking] createSession failed",
      status=response.status_code,
      statusText=response.reason_phrase,
      body=text_,
      hasCode=bool(code),
      codeLength=len(code) if code else None,
      apiUrl=api_base_url(),
    )
    raise RuntimeError(f"Failed to create bank session ({response.status_code}): {text_}")
  return response.json()


def _envelope_error_code(body: str) -> str | None:
  """The code of an Enable Banking error envelope ({"error": "CLOSED_SESSION", ...}), None for any other body."""
  try:
    envelope = json.loads(body)
  except ValueError:
    return None
  error = envelope.get("error") if isinstance(envelope, dict) else None
  return error if isinstance(error, str) else None


async def delete_session(session_id: str) -> None:
  """Revoke a session (DELETE /sessions/{id}). A session Enable Banking already dropped (404, a 401/403 naming it, or a 400
  whose error code is CLOSED_SESSION) is logged as a warning; any failure raises."""
  response = await authenticated_fetch(f"/sessions/{session_id}", {"method": "DELETE"})
  if not _ok(response):
    body = response.text
    already_gone = (
      response.status_code == 404
      or is_session_expired_response(response.status_code, body)
      or (response.status_code == 400 and _envelope_error_code(body) == "CLOSED_SESSION")
    )
    line = {"status": response.status_code, "statusText": response.reason_phrase, "body": body, "sessionId": session_id}
    if already_gone:
      log.warning("[enable-banking] deleteSession: session already gone at Enable Banking", **line)
    else:
      log.error("[enable-banking] deleteSession failed", **line)
    raise RuntimeError(f"Failed to revoke session ({response.status_code}): {body}")


# ── ASPSPs and authorization (ported early by banking.api.03 for the connect routes) ─────────────────────────────


def is_sandbox_mode() -> bool:
  """Whether the configured API is the sandbox (api.tilisy.com)."""
  return "tilisy" in api_base_url()


async def get_aspsps(country: str = "SE", psu_type: str | None = None) -> list[dict[str, Any]]:
  """getASPSPs: the supported banks for a country (GET /aspsps), for the PSU type asked for (else
  ENABLE_BANKING_PSU_TYPE, else business)."""
  resolved_psu_type = psu_type or settings.ENABLE_BANKING_PSU_TYPE or "business"
  is_sandbox = is_sandbox_mode()
  params = urlencode({"country": country, "sandbox": "true" if is_sandbox else "false", "psu_type": resolved_psu_type})
  response = await authenticated_fetch_with_retry(f"/aspsps?{params}")
  if not _ok(response):
    log.error(
      "[enable-banking] getASPSPs failed",
      status=response.status_code,
      statusText=response.reason_phrase,
      body=response.text,
      country=country,
      psuType=resolved_psu_type,
      sandbox=is_sandbox,
      apiUrl=api_base_url(),
    )
    raise RuntimeError(f"Failed to fetch banks ({response.status_code})")
  data = response.json()
  aspsps = data.get("aspsps") if isinstance(data, dict) else None
  return aspsps if aspsps else []


def select_preferred_auth_method(auth_methods: list[dict[str, Any]] | None, psu_type: str) -> dict[str, Any] | None:
  """The DECOUPLED auth method worth pinning explicitly, or None to let Enable Banking run the ASPSP's default flow.
  Pinned only when hidden (a hidden method is never used unless requested: Handelsbanken's Mobile BankID) and
  applicable to the PSU type (a missing or empty psu_types applies to all)."""
  for method in auth_methods or []:
    psu_types = method.get("psu_types")
    if method.get("approach") == "DECOUPLED" and method.get("hidden_method") is True and (not psu_types or psu_type in psu_types):
      return method
  return None


async def get_preferred_auth_method_details(aspsp_name: str, country: str, psu_type: str) -> dict[str, Any] | None:
  """The auth method to pin for a bank, with its metadata, or None for the ASPSP default (also on lookup failure, so
  banks that already work are untouched)."""
  try:
    aspsps = await get_aspsps(country, psu_type)
    aspsp = next((a for a in aspsps if a.get("name") == aspsp_name), None)
    return select_preferred_auth_method((aspsp or {}).get("auth_methods"), psu_type)
  except Exception as error:
    log.error(  # noqa: TRY400 - the TS console.error
      "[enable-banking] getPreferredAuthMethodDetails failed; using ASPSP default",
      aspspName=aspsp_name,
      country=country,
      psuType=psu_type,
      error=str(error),
    )
    return None


def _iso_now_plus_days(days: int) -> str:
  """`d = new Date(); d.setDate(d.getDate() + days); d.toISOString()` with the process zone UTC."""
  at = datetime.now(UTC) + timedelta(days=days)
  return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def start_authorization(
  aspsp_name: str,
  aspsp_country: str,
  redirect_url: str,
  state: str,
  psu_type: str = "personal",
  auth_method: str | None = None,
  company_id: str | None = None,
  credentials: dict[str, str] | None = None,
) -> dict[str, Any]:
  """POST /auth: start the bank authorization flow (consent valid 90 days). Returns `{url, authorization_id}`.

  Prefilled credentials are a convenience, never a requirement: a 4xx with them starts the authorization once more
  without. In connector mode the hosted proxy meters the per-company quota, so the company id rides in the
  X-Connector-Company header (only then: off the connector path the request stays byte-identical)."""
  request_body: dict[str, Any] = {
    "access": {"valid_until": _iso_now_plus_days(90)},
    "aspsp": {"name": aspsp_name, "country": aspsp_country},
    "state": state,
    "redirect_url": redirect_url,
    "psu_type": psu_type,
  }
  if auth_method:
    request_body["auth_method"] = auth_method
  if credentials:
    request_body["credentials"] = credentials
    request_body["credentials_autosubmit"] = False

  auth_headers = {connect.CONNECTOR_COMPANY_HEADER: company_id} if company_id and connect.bank_connector_mode() else None

  async def send(body: dict[str, Any]) -> httpx.Response:
    init: fetch_module.FetchInit = {"method": "POST", "body": json.dumps(body, separators=(",", ":"), ensure_ascii=False)}
    if auth_headers:
      init["headers"] = auth_headers
    return await authenticated_fetch("/auth", init)

  sent_body = request_body
  response = await send(sent_body)

  if not _ok(response) and sent_body.get("credentials") and 400 <= response.status_code < 500:
    # The upstream body is not logged: a validation error can echo the submitted value back.
    log.warning(
      "[enable-banking] startAuthorization rejected prefilled credentials; retrying without",
      status=response.status_code,
      aspspName=aspsp_name,
      aspspCountry=aspsp_country,
      psuType=psu_type,
      credentialKeys=list(sent_body["credentials"]),
    )
    sent_body = {k: v for k, v in sent_body.items() if k not in ("credentials", "credentials_autosubmit")}
    response = await send(sent_body)

  if not _ok(response):
    body = response.text
    carried_credentials = bool(sent_body.get("credentials"))
    log.error(
      "[enable-banking] startAuthorization failed",
      status=response.status_code,
      statusText=response.reason_phrase,
      body="[omitted: request carried credentials]" if carried_credentials else body,
      aspspName=aspsp_name,
      aspspCountry=aspsp_country,
      psuType=psu_type,
      redirectUrl=redirect_url,
      apiUrl=api_base_url(),
      requestBody=json.dumps({**sent_body, **({"credentials": "[redacted]"} if carried_credentials else {})}, separators=(",", ":"), ensure_ascii=False),
    )
    raise RuntimeError(f"Failed to start bank connection ({response.status_code}){'' if carried_credentials else f': {body}'}")

  return response.json()


# ── Balances and transactions (banking.api.04) ─────────────────────────────────────────────────────────────────────

MAX_PAGINATION_PAGES = 100
DEFAULT_PAGE_SIZE = 500

type TransactionsFetchStrategy = Literal["default", "longest"]


class TransactionsFetchError(Exception):
  """getAccountTransactions' non-OK response, with the status and raw body so the pagination caller can run the
  same first-page strategy/window fallbacks as get_all_transactions_with_raw."""

  def __init__(self, status: int, body: str) -> None:
    super().__init__(f"Failed to get transactions ({status}): {body}")
    self.status = status
    self.body = body


def _form_value(value: str) -> str:
  """One URLSearchParams value: every byte but ASCII alphanumerics and `*-._` percent-encoded, a space as `+`."""
  return quote_plus(value, safe="*").replace("~", "%7E")


def _transactions_endpoint(account_uid: str, date_from: str | None, date_to: str | None, continuation_key: str | None, strategy: str | None) -> str:
  params: list[tuple[str, str]] = []
  if date_from:
    params.append(("date_from", date_from))
  if date_to:
    params.append(("date_to", date_to))
  if continuation_key:
    params.append(("continuation_key", continuation_key))
  if strategy:
    params.append(("strategy", strategy))
  params.append(("limit", str(DEFAULT_PAGE_SIZE)))
  query = "&".join(f"{_form_value(k)}={_form_value(v)}" for k, v in params)
  return f"/accounts/{account_uid}/transactions?{query}"


async def get_account_balances(account_uid: str, psu: dict[str, str] | None = None) -> list[dict[str, Any]]:
  """GET /accounts/{uid}/balances: the balances the ASPSP reports (an empty list when it sends none). `psu` is the
  person who asked (api.open_banking.psu_headers); None for a background read."""
  endpoint = f"/accounts/{account_uid}/balances"
  response = await authenticated_fetch_with_retry(endpoint, {"headers": psu} if psu else None)
  if not _ok(response) and psu and is_psu_header_refusal(response.text):
    log.warning(
      "[enable-banking] getAccountBalances: bank refused the PSU headers, reading in the background", status=response.status_code, accountUid=account_uid
    )
    response = await authenticated_fetch_with_retry(endpoint)
  if not _ok(response):
    body = response.text
    log.error("[enable-banking] getAccountBalances failed", status=response.status_code, statusText=response.reason_phrase, body=body, accountUid=account_uid)
    raise RuntimeError(f"Failed to get account balances ({response.status_code}): {body}")
  data = response.json()
  balances = data.get("balances") if isinstance(data, dict) else None
  return balances if balances else []


# Balance-type preference orders, camelCase names and ISO 20022 codes alike, case-insensitively. Booked answers
# "what has the bank settled" (closingBooked over expected over interimBooked), available "what can be spent now".
BOOKED_BALANCE_TYPES = ["closingbooked", "clbd", "expected", "xpcd", "interimbooked", "itbd"]
AVAILABLE_BALANCE_TYPES = ["interimavailable", "itav", "closingavailable", "clav", "forwardavailable", "fwav"]


def _pick_balance_by_type(balances: list[dict[str, Any]], preference: list[str]) -> dict[str, Any] | None:
  for balance_type in preference:
    match = next((b for b in balances if isinstance(b.get("balance_type"), str) and b["balance_type"].lower() == balance_type), None)
    if match is not None:
      return match
  return None


def js_amount(value: Any) -> Decimal:
  """parseFloat(amount) as a Decimal with the digits of the JS number (NaN stays NaN). A JSON number (the connector's
  amounts) is read as String(number) first, so it gets the same digits as the direct path's decimal string."""
  number = js_parse_float(value if isinstance(value, str) else str(value))
  if math.isnan(number):
    return Decimal("NaN")
  if math.isinf(number):
    return Decimal("Infinity") if number > 0 else Decimal("-Infinity")
  return Decimal(js_number(number))


async def get_account_balance(account_uid: str, psu: dict[str, str] | None = None, account_currency: str | None = None) -> dict[str, Any] | None:
  """One BALANCES call: the booked amount (else the first reported balance) and the available amount when the ASPSP
  reports one, `{amount, referenceDate, type, available}` with Decimal amounts. None when the ASPSP reports no balances at
  all: the caller keeps its previous stored value instead of a fabricated 0.

  `referenceDate` and `type` are the bank's own day (None when it gave none) and type for the booked amount: a
  closingBooked balance is the close of that day, often yesterday. `account_currency` is the currency the account is
  stored under: a balance in another currency is never this account's balance (crm#1767); one without a usable currency
  code stays a candidate."""
  reported = await get_account_balances(account_uid, psu)
  wanted = usable_currency(account_currency)
  balances = [b for b in reported if usable_currency((b.get("balance_amount") or {}).get("currency")) in (None, wanted)] if wanted else reported
  balance = _pick_balance_by_type(balances, BOOKED_BALANCE_TYPES) or (balances[0] if balances else None)
  if not balance:
    return None
  available_balance = _pick_balance_by_type(balances, AVAILABLE_BALANCE_TYPES)
  available = js_amount(available_balance["balance_amount"]["amount"]) if available_balance else None
  return {
    "amount": js_amount(balance["balance_amount"]["amount"]),
    "referenceDate": balance.get("reference_date") or None,
    "type": balance.get("balance_type"),
    "available": available if available is not None and available.is_finite() else None,
  }


async def get_account_transactions(
  account_uid: str,
  date_from: str | None = None,
  date_to: str | None = None,
  continuation_key: str | None = None,
  strategy: TransactionsFetchStrategy | None = None,
) -> dict[str, Any]:
  """One page of GET /accounts/{uid}/transactions. A dead session raises SessionExpiredError, a 429 the rate-limited
  AspspUnavailableError, any other refusal TransactionsFetchError."""
  response = await authenticated_fetch_with_retry(_transactions_endpoint(account_uid, date_from, date_to, continuation_key, strategy))
  if not _ok(response):
    body = response.text
    log.error(
      "[enable-banking] getAccountTransactions failed",
      status=response.status_code,
      statusText=response.reason_phrase,
      body=body,
      accountUid=account_uid,
      dateFrom=date_from,
      dateTo=date_to,
      strategy=strategy,
      hasContinuationKey=bool(continuation_key),
    )
    if is_session_expired_response(response.status_code, body):
      raise SessionExpiredError(response.status_code, body)
    if response.status_code == 429:
      raise bank_rate_limited(response.status_code, response.headers.get("retry-after"), body, date_from)
    raise TransactionsFetchError(response.status_code, body)
  return response.json()


# Lookback windows (days before date_to) stepped through when an ASPSP rejects the requested history: descending, so
# each fallback is strictly narrower. PSD2 obliges ~90 days without fresh SCA; the smaller rungs cover banks below it.
ASPSP_HISTORY_FALLBACK_DAYS = (90, 60, 30)


def _is_aspsp_error(body: str) -> bool:
  """Enable Banking's envelope for an upstream-bank failure: the same for a window beyond the bank's limit and for a
  bank refusing right now, so the recovery plan decides with what the account accepted before (#2202)."""
  return "ASPSP_ERROR" in body or "interacting with ASPSP" in body


def _is_wrong_transactions_period(body: str) -> bool:
  """Enable Banking's 422 WRONG_TRANSACTIONS_PERIOD: the bank refused the window. Seen at Nordea for windows the same
  accounts answered the day before and after, so it is read like ASPSP_ERROR."""
  return "WRONG_TRANSACTIONS_PERIOD" in body


def _next_narrower_date_from(current_date_from: str | None, date_to: str | None) -> str | None:
  """The next strictly narrower date_from on the 90/60/30 ladder anchored to date_to; None when none remains."""
  if not date_to:
    return None
  anchor = parse_utc_day(date_to)
  if anchor is None:
    return None
  for days in ASPSP_HISTORY_FALLBACK_DAYS:
    candidate = iso_day(anchor - days * DAY_MS)
    if not current_date_from or candidate > current_date_from:
      return candidate
  return None


def plan_first_page_recovery(
  *,
  status: int,
  body: str,
  page: int,
  has_continuation_key: bool,
  active_strategy: str | None,
  active_date_from: str | None,
  date_to: str | None,
  accepted_history_days: int | None,
) -> dict[str, Any]:
  """planFirstPageRecovery, shared by both pagination loops (only page 0 without a continuation_key: a key is scoped
  to the window/strategy that produced it): {'type': 'drop-strategy'} | {'type': 'narrow', 'dateFrom'} |
  {'type': 'aspsp-unavailable', 'reason'} | {'type': 'give-up'}."""
  if page != 0 or has_continuation_key:
    return {"type": "give-up"}
  period_refused = status == 422 and _is_wrong_transactions_period(body)
  if status != 400 and not period_refused:
    return {"type": "give-up"}
  # Drop an unsupported strategy first: preserves the full requested window.
  if active_strategy:
    return {"type": "drop-strategy"}
  if not period_refused and not _is_aspsp_error(body):
    return {"type": "give-up"}
  # A window this account has fetched before says width is not the problem: stop. Wider than that: retry once at
  # the known-good width instead of spending three rungs on a bank that is saying no.
  requested_days = history_window_days(active_date_from, date_to)
  if accepted_history_days is not None and requested_days is not None:
    if requested_days <= accepted_history_days:
      return {"type": "aspsp-unavailable", "reason": "window-already-accepted"}
    narrowed = date_from_days_before(date_to, accepted_history_days)
    if narrowed:
      return {"type": "narrow", "dateFrom": narrowed}
  # No accepted width on record (first sync, legacy rows): step date_from toward date_to so a partial sync survives.
  narrowed = _next_narrower_date_from(active_date_from, date_to)
  if narrowed:
    return {"type": "narrow", "dateFrom": narrowed}
  return {"type": "aspsp-unavailable", "reason": "ladder-exhausted"}


def _bank_unavailable(account_uid: str, status: int, body: str, reason: str, active_date_from: str | None, date_to: str | None) -> AspspUnavailableError:
  log.warning(
    "[enable-banking] ASPSP refused a request that narrowing cannot fix; treating the bank as unavailable",
    accountUid=account_uid,
    reason=reason,
    dateFrom=active_date_from,
    dateTo=date_to,
    status=status,
    body=body,
  )
  return AspspUnavailableError(status, body, reason, active_date_from)


def _log_recovery(recovery: dict[str, Any], account_uid: str, strategy: str | None, previous_date_from: str | None, date_to: str | None, body: str) -> None:
  if recovery["type"] == "drop-strategy":
    log.warning("[enable-banking] strategy rejected by API, retrying without strategy", accountUid=account_uid, strategy=strategy, body=body)
  elif recovery["type"] == "narrow":
    log.warning(
      "[enable-banking] ASPSP rejected history window, retrying with narrower date_from",
      accountUid=account_uid,
      previousDateFrom=previous_date_from,
      nextDateFrom=recovery["dateFrom"],
      dateTo=date_to,
      body=body,
    )


async def get_all_transactions(
  account_uid: str,
  date_from: str | None = None,
  date_to: str | None = None,
  strategy: TransactionsFetchStrategy | None = None,
  options: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
  """Every page of the account's transactions (at most MAX_PAGINATION_PAGES), with the same first-page fallbacks as
  get_all_transactions_with_raw. `options`: {acceptedHistoryDays} (HistoryWindowOptions)."""
  all_transactions: list[dict[str, Any]] = []
  continuation_key: str | None = None
  page = 0
  active_strategy: str | None = strategy
  active_date_from = date_from  # narrowed in place when the ASPSP rejects the window
  while True:
    try:
      response = await get_account_transactions(account_uid, active_date_from, date_to, continuation_key, active_strategy)  # type: ignore[arg-type]
    except TransactionsFetchError as error:
      recovery = plan_first_page_recovery(
        status=error.status,
        body=error.body,
        page=page,
        has_continuation_key=bool(continuation_key),
        active_strategy=active_strategy,
        active_date_from=active_date_from,
        date_to=date_to,
        accepted_history_days=(options or {}).get("acceptedHistoryDays"),
      )
      _log_recovery(recovery, account_uid, active_strategy, active_date_from, date_to, error.body)
      if recovery["type"] == "drop-strategy":
        active_strategy = None
        continue
      if recovery["type"] == "narrow":
        active_date_from = recovery["dateFrom"]
        continue
      if recovery["type"] == "aspsp-unavailable":
        raise _bank_unavailable(account_uid, error.status, error.body, recovery["reason"], active_date_from, date_to) from error
      raise
    all_transactions.extend(response["transactions"])
    continuation_key = response.get("continuation_key")
    page += 1
    if page >= MAX_PAGINATION_PAGES:
      log.warning(f"[enable-banking] Pagination cap reached ({MAX_PAGINATION_PAGES} pages) for account {account_uid}")
      break
    if not continuation_key:
      break
  return all_transactions


async def get_all_transactions_with_raw(
  account_uid: str,
  date_from: str | None = None,
  date_to: str | None = None,
  strategy: TransactionsFetchStrategy | None = None,
  options: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Every page with the raw response text for archival: `{transactions, rawPages, requestedDateFrom,
  effectiveDateFrom, narrowed, truncated}`. An unsupported strategy is dropped once, an ASPSP_ERROR first page narrows the window
  (90/60/30, or straight to options.acceptedHistoryDays), and a refusal narrowing cannot fix raises
  AspspUnavailableError. effectiveDateFrom is the date_from the bank finally answered (#2202). truncated: paging stopped
  at MAX_PAGINATION_PAGES while the bank still handed out a continuation key, so the window is incomplete (PH 195).
  `options`: {acceptedHistoryDays, psu} (psu: the person who asked, dropped once if the bank refuses the headers)."""
  all_transactions: list[dict[str, Any]] = []
  raw_pages: list[str] = []
  continuation_key: str | None = None
  page = 0
  active_strategy: str | None = strategy
  active_date_from = date_from
  active_psu: dict[str, str] | None = (options or {}).get("psu")
  while True:
    response = await authenticated_fetch_with_retry(
      _transactions_endpoint(account_uid, active_date_from, date_to, continuation_key, active_strategy), {"headers": active_psu} if active_psu else None
    )
    if not _ok(response):
      body = response.text
      # Before any other recovery: a refused PSU header says nothing about the strategy or the window.
      if active_psu and is_psu_header_refusal(body):
        log.warning(
          "[enable-banking] getAllTransactionsWithRaw: bank refused the PSU headers, reading in the background",
          status=response.status_code,
          accountUid=account_uid,
          page=page,
        )
        active_psu = None
        continue
      recovery = plan_first_page_recovery(
        status=response.status_code,
        body=body,
        page=page,
        has_continuation_key=bool(continuation_key),
        active_strategy=active_strategy,
        active_date_from=active_date_from,
        date_to=date_to,
        accepted_history_days=(options or {}).get("acceptedHistoryDays"),
      )
      _log_recovery(recovery, account_uid, active_strategy, active_date_from, date_to, body)
      if recovery["type"] == "drop-strategy":
        active_strategy = None
        continue
      if recovery["type"] == "narrow":
        active_date_from = recovery["dateFrom"]
        continue
      if recovery["type"] == "aspsp-unavailable":
        raise _bank_unavailable(account_uid, response.status_code, body, recovery["reason"], active_date_from, date_to)
      # An expired PSD2 session is an expected end of life for a consent: logged at warn, so only the genuine
      # ASPSP/upstream failures reach the error panel.
      line = {
        "status": response.status_code,
        "statusText": response.reason_phrase,
        "body": body,
        "accountUid": account_uid,
        "dateFrom": active_date_from,
        "dateTo": date_to,
        "strategy": active_strategy,
        "page": page,
        "hasContinuationKey": bool(continuation_key),
      }
      if is_session_expired_response(response.status_code, body):
        log.warning("[enable-banking] getAllTransactionsWithRaw: bank session expired", **line)
        raise SessionExpiredError(response.status_code, body)
      # A 401/403 naming no session is the application being refused, not this consent.
      if is_credential_rejection(response.status_code, body):
        log.warning("[enable-banking] getAllTransactionsWithRaw: application credentials refused", **line)
        raise ProviderCredentialError(response.status_code, body)
      if response.status_code == 429:
        log.warning("[enable-banking] getAllTransactionsWithRaw: bank rate limit", **line)
        raise bank_rate_limited(response.status_code, response.headers.get("retry-after"), body, active_date_from)
      log.error("[enable-banking] getAllTransactionsWithRaw failed", **line)
      raise RuntimeError(f"Failed to get transactions ({response.status_code}): {body}")

    raw_text = response.text
    raw_pages.append(raw_text)
    data = json.loads(raw_text)
    all_transactions.extend(data["transactions"])
    continuation_key = data.get("continuation_key")
    page += 1
    if not continuation_key:
      break
    if page >= MAX_PAGINATION_PAGES:
      log.warning(f"[enable-banking] Pagination cap reached ({MAX_PAGINATION_PAGES} pages) for account {account_uid}")
      break
  return {
    "transactions": all_transactions,
    "rawPages": raw_pages,
    "requestedDateFrom": date_from,
    "effectiveDateFrom": active_date_from,
    "narrowed": active_date_from != date_from,
    "truncated": bool(continuation_key),
  }


_DOMESTIC_ACCOUNT_SCHEMES = frozenset({"BBAN", "BGNR", "PGNR"})


def pick_account_identifier(account: Mapping[str, Any] | None, additional: list[Any] | None = None) -> str | None:
  """The best single identifier for a counterparty account: IBAN first, then a domestic scheme (BBAN, Bankgiro,
  Plusgiro) from the primary identifier or the additional list. Anything else (card PANs, customer numbers) is not an
  account and never lands in transactions.counterparty_account."""
  if account and account.get("iban"):
    return account["iban"]
  candidates: list[Any] = []
  if account and account.get("other"):
    candidates.append(account["other"])
  if additional:
    candidates.extend(additional)
  iban = next((i for i in candidates if _scheme(i) == "IBAN" and bool(i.get("identification"))), None)
  if iban is not None:
    return iban["identification"]
  domestic = next((i for i in candidates if _scheme(i) in _DOMESTIC_ACCOUNT_SCHEMES and bool(i.get("identification"))), None)
  return domestic["identification"] if domestic is not None else None


def _template_number(value: float) -> str:
  """`${number}`."""
  if math.isnan(value):
    return "NaN"
  if math.isinf(value):
    return "Infinity" if value > 0 else "-Infinity"
  return js_number(value)


def convert_transaction(tx: Mapping[str, Any], account_currency: str) -> dict[str, Any]:
  """An Enable Banking transaction in the ledger's BankTransaction shape. The sign comes from credit_debit_indicator
  (CRDT money in, positive). The amount is a Decimal with the JS number's digits; keys the TS left undefined are
  absent."""
  raw = tx["transaction_amount"]["amount"]
  raw_amount = js_parse_float(raw if isinstance(raw, str) else str(raw))
  is_credit = tx.get("credit_debit_indicator") == "CRDT"
  magnitude = js_amount(raw).copy_abs()
  amount = magnitude if is_credit else magnitude.copy_negate()  # -Math.abs: a zero debit is -0

  creditor_name = (tx.get("creditor") or {}).get("name") or tx.get("creditor_name")
  debtor_name = (tx.get("debtor") or {}).get("name") or tx.get("debtor_name")

  # Enable Banking's codes arrive as {description, code, sub_code} objects: flattened once here with the rule the
  # Connect service applies on its side, so the label derivation sees a string and the column receives text.
  bank_transaction_code = connect.normalize_bank_transaction_code(tx.get("bank_transaction_code"))
  proprietary_bank_transaction_code = connect.normalize_bank_transaction_code(tx.get("proprietary_bank_transaction_code"))

  remittance = " ".join(r for r in (tx.get("remittance_information") or []) if js_trim(r))
  counterparty_name = debtor_name if is_credit else creditor_name
  # The bank's payment message, the counterparty name, a Swedish label from the codes the bank did send, then the
  # Swedish neutral.
  description = (
    remittance
    or counterparty_name
    or derive_transaction_label(
      {
        "bankTransactionCode": bank_transaction_code,
        "proprietaryBankTransactionCode": proprietary_bank_transaction_code,
        "mcc": tx.get("merchant_category_code"),
        "isCredit": is_credit,
      }
    )
    or FALLBACK_DESCRIPTION
  )
  counterparty_account = (
    pick_account_identifier(tx.get("debtor_account"), tx.get("debtor_account_additional_identification"))
    if is_credit
    else pick_account_identifier(tx.get("creditor_account"), tx.get("creditor_account_additional_identification"))
  )
  # The bank's dates as Swedish days: a date as written, a date-time with an offset on the day it fell on in Stockholm.
  raw_booking_date = tx.get("booking_date")
  booking_date = bank_booking_day(raw_booking_date)
  value_date = bank_booking_day(tx.get("value_date"))
  out: dict[str, Any] = {
    "id": tx.get("entry_reference")
    or tx.get("transaction_id")
    or f"{'undefined' if raw_booking_date is None else raw_booking_date}_{_template_number(raw_amount)}",
    "date": value_date or booking_date or today_iso_stockholm(),
    "booking_date": booking_date or value_date or today_iso_stockholm(),
    "amount": amount,
    "currency": tx["transaction_amount"].get("currency") or account_currency,
    "description": description,
  }
  optional = {
    "counterparty_name": counterparty_name,
    "counterparty_account": counterparty_account,
    "reference": js_trim(tx.get("reference_number") or "") or None,
    "value_date": value_date,
    "provider_transaction_id": tx.get("entry_reference") or tx.get("transaction_id") or None,
    "merchant_category_code": tx.get("merchant_category_code"),
    "bank_transaction_code": bank_transaction_code,
    "proprietary_bank_transaction_code": proprietary_bank_transaction_code,
  }
  out.update({k: v for k, v in optional.items() if v is not None})
  return out
