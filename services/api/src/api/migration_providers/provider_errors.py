"""Code-mapped errors for calls to the migration providers (port of src/lib/providers/with-provider-call.ts,
fortnox/oauth-error.ts, and the error types of fortnox/client.ts and bokio/client.ts; ported early by
import_export.api.02, whose routes answer every provider failure through them).

classify_provider_error turns a provider client's HTTP failure or a network error into a structured code, so the
message and remediation stay the same across providers without each call site repeating the mapping. Fortnox is the
one provider with a typed reading of "this account may not read this resource" (fortnox_refusal), and every Fortnox
door classifies through it, so the migration job, the SIE preview and the underlag import cannot disagree.
"""

import math
import re
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, Final, Literal

import httpx

from api.common.fetch_with_timeout import is_timeout_error
from api.common.js_error import js_trim
from api.common.js_json import json_parse

type ProviderCallErrorCode = Literal[
  "PROVIDER_AUTH_EXPIRED",
  "PROVIDER_RESOURCE_FORBIDDEN",
  "PROVIDER_LICENSE_MISSING",
  "PROVIDER_API_MODULE_INACTIVE",
  "BOKIO_PLAN_NO_API",
  "PROVIDER_RATE_LIMITED",
  "PROVIDER_UNREACHABLE",
  "PROVIDER_TIMEOUT",
  "PROVIDER_UPSTREAM_ERROR",
  "PROVIDER_CONFIGURATION_ERROR",
]


class ProviderCallError(Exception):
  def __init__(
    self,
    code: ProviderCallErrorCode,
    provider: str,
    message: str,
    *,
    status: int | None = None,
    retry_after_seconds: float | None = None,
    provider_code: str | None = None,
    credential_revision: str | None = None,
  ) -> None:
    super().__init__(message)
    self.code: ProviderCallErrorCode = code
    self.provider = provider
    self.status = status
    self.retry_after_seconds = retry_after_seconds
    self.provider_code = provider_code
    self.credential_revision = credential_revision


class ConsentResolutionError(Exception):
  """resolve_consent's own answer about the stored connection, the plain `{status, message}` object resolveConsent throws:
  404 no such consent, 403 not in a usable status, 401 no usable token, 400 no provider, 500 rotated tokens lost. It is
  not a provider's answer, so classify_provider_error leaves it unread, as the TS did what was no Error."""

  def __init__(self, status: int, message: str) -> None:
    super().__init__(message)
    self.status = status


# ── Fortnox ──────────────────────────────────────────────────────────────────────────────────────────────────────


def fortnox_retry_after(value: str | None) -> int | None:
  """The seconds a Retry-After header asks for (a number or an HTTP date), or None."""
  if not value or re.match(r"-\d", js_trim(value)):
    return None
  trimmed = js_trim(value)
  if re.fullmatch(r"\d+(?:\.\d+)?", trimmed, re.ASCII):
    seconds = float(trimmed)
  else:
    try:
      seconds = parsedate_to_datetime(trimmed).timestamp() - time.time()
    except ValueError:
      return None
  return max(0, math.ceil(seconds)) if math.isfinite(seconds) else None


class FortnoxOAuthError(Exception):
  """Token endpoint failures keep machine-readable evidence without logging response bodies."""

  def __init__(self, operation: Literal["refresh", "exchange"], status: int, provider_code: str | None = None, retry_after_seconds: int | None = None) -> None:
    super().__init__(f"Fortnox token {operation} failed: HTTP {status}{f' ({provider_code})' if provider_code else ''}")
    self.operation = operation
    self.status = status
    self.provider_code = provider_code
    self.retry_after_seconds = retry_after_seconds

  @classmethod
  def from_response(cls, response: httpx.Response, operation: Literal["refresh", "exchange"]) -> "FortnoxOAuthError":
    try:
      body: Any = json_parse(response.content)
    except (ValueError, RecursionError):
      body = None
    raw = body.get("error") if isinstance(body, dict) else None
    code = raw if isinstance(raw, str) and re.fullmatch(r"[a-zA-Z0-9_]{1,80}", raw) else None
    return cls(operation, response.status_code, code, fortnox_retry_after(response.headers.get("Retry-After")))


class FortnoxApiError(Exception):
  def __init__(self, message: str, status_code: int, body: str | None = None, retry_after_ms: float | None = None) -> None:
    super().__init__(message)
    self.status_code = status_code
    self.body = body
    self.retry_after_ms = retry_after_ms


def _error_information(parsed: Any) -> dict[str, Any]:
  info = parsed.get("ErrorInformation") if isinstance(parsed, dict) else None
  return info if isinstance(info, dict) else {}


def _coalesce(*values: Any) -> Any:
  return next((v for v in values if v is not None), None)


def fortnox_api_error_code(error: object) -> str | None:
  """Fortnox's numeric resource error code, spelled `code` or `Code` in live answers. What a code means for a refusal
  is read in fortnox_refusal, nowhere else."""
  if not isinstance(error, FortnoxApiError) or not error.body:
    return None
  try:
    info = _error_information(json_parse(error.body))
  except (ValueError, RecursionError):
    return None
  code = _coalesce(info.get("code"), info.get("Code"))
  if isinstance(code, bool):
    return None
  if isinstance(code, (int, float)):
    return str(int(code)) if code == int(code) else str(code)
  return code if isinstance(code, str) and re.fullmatch(r"\d+", code, re.ASCII) else None


def fortnox_error_message(error: object) -> str | None:
  """The readable message of a Fortnox error body, or None when the body is empty or not in that shape."""
  if not isinstance(error, FortnoxApiError) or not error.body:
    return None
  try:
    parsed = json_parse(error.body)
  except (ValueError, RecursionError):
    return js_trim(error.body)[:300] or None
  info = _error_information(parsed)
  message = _coalesce(info.get("message"), info.get("Message"), parsed.get("message") if isinstance(parsed, dict) else None)
  return js_trim(message)[:300] if isinstance(message, str) and js_trim(message) else None


type FortnoxRefusalReason = Literal["api_license", "license", "permission"]
"""api_license: the account has no API licence at all (2001103). license: the company lacks the module a scope needs
(2001101). permission: the call may not read this resource (2000663, or a register the user who connected may not
see)."""


@dataclass(frozen=True, slots=True)
class FortnoxRefusal:
  reason: FortnoxRefusalReason
  documented: bool
  """Fortnox named the cause with a code it documents. Callers that suspend scheduled work on a refusal require it."""


_DOCUMENTED_REFUSALS: Final[dict[str, FortnoxRefusalReason]] = {
  "2001103": "api_license",  # "Api-licens saknas."
  "2001101": "license",  # "Det finns ingen aktiv licens för önskat scope"
  "2000663": "permission",  # "Har inte behörighet för scope"
}

_REFUSAL_TEXT: Final = re.compile(r"beh[öo]righet|r[äa]ttighet|scope|licens|licence|license|permission|unauthori[sz]ed", re.IGNORECASE)


def fortnox_refusal(error: object) -> FortnoxRefusal | None:
  """The one reading of a Fortnox refusal, None when the error is not one (a dead token answers 401, an outage 5xx).

  An ordinary connection reads with the rights of the Fortnox user who approved it, so a register that user may not
  see is refused although the integration's scopes cover it, with an undocumented code per register under either 403
  or 400. Those are read from the status (a 403 is a refusal) or from the sentence on a 400."""
  if not isinstance(error, FortnoxApiError) or error.status_code >= 500 or error.status_code == 429:
    return None
  code = fortnox_api_error_code(error)
  documented = _DOCUMENTED_REFUSALS.get(code) if code else None
  if documented:
    return FortnoxRefusal(documented, True)
  if error.status_code not in (403, 400):
    return None
  text = f"{error.body or ''} {fortnox_error_message(error) or ''}"
  if error.status_code == 400 and not _REFUSAL_TEXT.search(text):
    return None
  reason: FortnoxRefusalReason = (
    "api_license" if re.search(r"api-licens", text, re.IGNORECASE) else "license" if re.search(r"licens|licence|license", text, re.IGNORECASE) else "permission"
  )
  return FortnoxRefusal(reason, False)


# ── Bokio ────────────────────────────────────────────────────────────────────────────────────────────────────────


class BokioApiError(Exception):
  def __init__(self, message: str, status_code: int, body: str | None = None) -> None:
    super().__init__(message)
    self.status_code = status_code
    self.body = body


def is_bokio_price_plan_error(error: object) -> bool:
  """Bokio's 403 for a company whose price plan has no API access; the token may be fine."""
  return isinstance(error, BokioApiError) and error.status_code == 403 and "price_plan_feature_required" in (error.body or "").lower()


# ── Classification ───────────────────────────────────────────────────────────────────────────────────────────────

_CONFIGURATION_CODES = ("invalid_client", "unauthorized_client", "invalid_request", "unsupported_grant_type", "invalid_scope")


def _is_network_error(error: BaseException) -> bool:
  """The TS read undici's TypeError('fetch failed') and its cause codes; httpx raises its own transport errors."""
  return isinstance(error, (httpx.TransportError, ConnectionError))


def is_missing_license_error(message: str) -> bool:
  """A token or OAuth failure that means the integration licence is missing, not an expired grant: re-authorizing
  loops until the customer orders the add-on again. Never matches invalid_grant, which a reconnect revives."""
  haystack = message.lower()
  return any(needle in haystack for needle in ("error_missing_license", "missing_license", "missing license", "not have enough licenses"))


def is_api_module_inactive_error(message: str) -> bool:
  """Visma's 403 for a plan without the API module ("No access to module: api_standard"): the stored tokens are
  valid and the fix is on the customer's side."""
  return re.search(r"no access to module", message, re.IGNORECASE) is not None


def fortnox_login_licence_refusal(error: str) -> Literal["scope", "app"] | None:
  """Which licence a Fortnox login refusal names, from the `error` of the authorize redirect: the company lacks the
  licence a requested scope needs, or the licence of the app itself."""
  return {"error_missing_license": "scope", "error_missing_app_license": "app"}.get(error)  # type: ignore[return-value]


def classify_provider_error(error: object, *, grant_proven: bool = False) -> ProviderCallErrorCode | None:
  """The structured code of a provider client's error, or None (the caller falls back to its own code).

  `grant_proven`: an earlier provider call in the same run already returned data, so the token is alive and a 403 is
  the provider closing one resource. Left False, an opaque 403 cannot be told from a revoked grant and keeps saying
  "reconnect". A 401 is never downgraded: that is a dead token."""
  if isinstance(error, FortnoxOAuthError):
    if error.status == 429:
      return "PROVIDER_RATE_LIMITED"
    if error.status >= 500:
      return "PROVIDER_UPSTREAM_ERROR"
    if error.provider_code in _CONFIGURATION_CODES:
      return "PROVIDER_CONFIGURATION_ERROR"
    if error.provider_code in ("error_missing_license", "error_missing_app_license"):
      return "PROVIDER_LICENSE_MISSING"
    if error.operation == "refresh" and error.provider_code == "invalid_grant":
      return "PROVIDER_AUTH_EXPIRED"
    return "PROVIDER_UPSTREAM_ERROR"
  refusal = fortnox_refusal(error)
  if refusal:
    return "PROVIDER_LICENSE_MISSING" if refusal.reason == "api_license" else "PROVIDER_RESOURCE_FORBIDDEN"
  if is_bokio_price_plan_error(error):
    return "BOKIO_PLAN_NO_API"
  if isinstance(error, ProviderCallError):
    # An error labelled from one response cannot know the run's history, so a 403 already labelled AUTH_EXPIRED is
    # read again here with it.
    if error.code == "PROVIDER_AUTH_EXPIRED" and error.status == 403 and grant_proven:
      return "PROVIDER_RESOURCE_FORBIDDEN"
    return error.code
  if not isinstance(error, BaseException) or isinstance(error, ConsentResolutionError):
    return None

  status = _coalesce(getattr(error, "status_code", None), getattr(error, "status", None))
  # Provider clients carry the response body apart from the message; both can hold the discriminating string.
  body = getattr(error, "body", None)
  haystack = f"{error} {body}" if isinstance(body, str) else str(error)
  # Before the status: a 401/403 with a module or licence body is a subscription problem, not a dead token.
  if is_api_module_inactive_error(haystack):
    return "PROVIDER_API_MODULE_INACTIVE"
  if is_missing_license_error(haystack):
    return "PROVIDER_LICENSE_MISSING"

  if isinstance(status, (int, float)) and not isinstance(status, bool):
    if status == 403 and grant_proven:
      return "PROVIDER_RESOURCE_FORBIDDEN"
    if status in (401, 403):
      return "PROVIDER_AUTH_EXPIRED"
    if status == 429:
      return "PROVIDER_RATE_LIMITED"
    if status >= 500:
      return "PROVIDER_UPSTREAM_ERROR"
  # Before the network check: a provider too slow to answer is not one that cannot be reached.
  if is_timeout_error(error) or isinstance(error, httpx.TimeoutException):
    return "PROVIDER_TIMEOUT"
  if _is_network_error(error):
    return "PROVIDER_UNREACHABLE"
  return None


_SUBSCRIPTION_REFUSAL_CODES: Final[frozenset[str]] = frozenset({"PROVIDER_LICENSE_MISSING", "PROVIDER_API_MODULE_INACTIVE", "BOKIO_PLAN_NO_API"})
_REFUSAL_CODES: Final[frozenset[str]] = _SUBSCRIPTION_REFUSAL_CODES | {"PROVIDER_AUTH_EXPIRED", "PROVIDER_RESOURCE_FORBIDDEN"}


def is_provider_refusal(error: object) -> bool:
  """Whether the provider refused, as opposed to failed: the next call gets the same answer until someone acts at the
  provider or on the connection."""
  return classify_provider_error(error) in _REFUSAL_CODES


def subscription_refusal(error: object) -> ProviderCallErrorCode | None:
  """The refusal `error` is when it is the customer's subscription at the provider (no licence, no API module, a
  Bokio plan without API access), or None. A door that meets one in a preliminary read stops with it."""
  code = classify_provider_error(error)
  return code if code in _SUBSCRIPTION_REFUSAL_CODES else None


type ProviderRefusalReason = Literal["license", "permission"]


def provider_refusal_reason(error: object) -> ProviderRefusalReason:
  """Why the provider refused a register read as PROVIDER_RESOURCE_FORBIDDEN: activating a module cures "license",
  granting the right (or connecting as a user who has it) cures "permission". Providers that do not say read as
  permission."""
  refusal = fortnox_refusal(error)
  return "license" if refusal and refusal.reason in ("license", "api_license") else "permission"
