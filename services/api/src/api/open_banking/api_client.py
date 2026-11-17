"""Enable Banking API client (port of src/extensions/general/enable-banking/lib/api-client.ts, in part: ported early by
banking.api.01 for the session health probe). The rest of the client (ASPSPs, authorization, sessions, balances,
transactions) lands with banking.api.04.

Requests go to Enable Banking directly with the app's JWT, or through the hosted Accounted Connect proxy when the
instance has no credentials of its own (lib/connect, owned by mcp: stubs until it lands).
"""

import asyncio
import json
import math
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Literal

import httpx
import structlog

from api.common import fetch as fetch_module
from api.mcp import service as connect
from api.settings import settings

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


async def delete_session(session_id: str) -> None:
  """Revoke a session (DELETE /sessions/{id}). A session Enable Banking already dropped is logged as a warning;
  any failure raises."""
  response = await authenticated_fetch(f"/sessions/{session_id}", {"method": "DELETE"})
  if not _ok(response):
    body = response.text
    already_gone = response.status_code == 404 or is_session_expired_response(response.status_code, body)
    line = {"status": response.status_code, "statusText": response.reason_phrase, "body": body, "sessionId": session_id}
    if already_gone:
      log.warning("[enable-banking] deleteSession: session already gone at Enable Banking", **line)
    else:
      log.error("[enable-banking] deleteSession failed", **line)
    raise RuntimeError(f"Failed to revoke session ({response.status_code}): {body}")
