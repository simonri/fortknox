"""bank_connection.sync_failed: one durable, redacted row per failed sync, whichever path answered (port of
src/extensions/general/enable-banking/lib/sync-failure-event.ts, ported early by banking.api.01).

The log lines expire and error_message is the same sentence for every cause; this event says which class of failure
it was. Never a raw provider body: the diagnostic is a class name plus a scrubbed phrase.
"""

import json
import math
import re
from collections.abc import Awaitable, Callable
from typing import Any

import structlog

from api.events.types import BankConnectionSyncFailed, CoreEvent, event
from api.mcp import service as connect
from api.open_banking.api_client import AspspUnavailableError, ConnectorSyncError, SessionExpiredError
from api.open_banking.sync_lease import rate_limit_cooldown_ms

log = structlog.get_logger("enable-banking:sync-failed")

DIAGNOSTIC_MAX = 160
_EB_CODE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def redact_diagnostic(value: str) -> str:
  out = re.sub(r"\{[\s\S]*\}", "{…}", value)
  out = re.sub(r"\[[\s\S]*\]", "[…]", out)
  out = re.sub(r"[<>]", " ", out)
  out = re.sub(r"https?://\S+", "(url)", out, flags=re.IGNORECASE)
  out = re.sub(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", "(email)", out)
  out = re.sub(r"\d{4,}", "(digits)", out)
  out = re.sub(r"\s+", " ", out).strip()
  return out[:DIAGNOSTIC_MAX]


def _parse(body: str) -> Any:
  try:
    return json.loads(body)
  except ValueError:
    return None


def _extract_eb_code(body: str) -> str | None:
  parsed = _parse(body)
  if not isinstance(parsed, dict):
    return None
  code = parsed.get("code")
  if isinstance(code, int | float) and not isinstance(code, bool):
    return str(int(code)) if float(code).is_integer() else str(code)
  candidate = code if isinstance(code, str) else parsed.get("error") if isinstance(parsed.get("error"), str) else None
  return candidate if candidate is not None and _EB_CODE.fullmatch(candidate) else None


def _extract_provider_token(body: str) -> str | None:
  parsed = _parse(body)
  error = parsed.get("error") if isinstance(parsed, dict) else None
  return error if isinstance(error, str) and _EB_CODE.fullmatch(error) else None


def classify_bank_sync_failure(error: BaseException | Any) -> dict[str, Any]:
  if isinstance(error, SessionExpiredError):
    eb_code = _extract_eb_code(error.body)
    return {
      "errorClass": "session_expired",
      "diagnostic": f"SessionExpiredError: bank session expired (HTTP {error.status})",
      "httpStatus": error.status,
      **({"ebCode": eb_code} if eb_code else {}),
    }
  if isinstance(error, AspspUnavailableError) and error.reason == "rate-limited":
    eb_code = _extract_provider_token(error.body) or _extract_eb_code(error.body)
    cooldown = rate_limit_cooldown_ms(error)
    rate = error.rate_limit or {}
    return {
      "errorClass": "rate_limited",
      "diagnostic": f"AspspUnavailableError: bank rate limit (HTTP {error.status}{', quota exhausted' if rate.get('dailyQuota') else ''})",
      "httpStatus": error.status,
      **({"ebCode": eb_code} if eb_code else {}),
      **({"cooldownSeconds": math.floor(cooldown / 1000 + 0.5)} if cooldown is not None else {}),
      **({"bankRetryAfterSeconds": rate["retryAfterSeconds"]} if rate.get("retryAfterSeconds") is not None else {}),
    }
  if isinstance(error, AspspUnavailableError):
    eb_code = _extract_eb_code(error.body)
    return {
      "errorClass": "bank_unavailable",
      "diagnostic": f"AspspUnavailableError: bank unavailable (HTTP {error.status}, {redact_diagnostic(str(error.reason))})",
      "httpStatus": error.status,
      **({"ebCode": eb_code} if eb_code else {}),
    }
  if isinstance(error, ConnectorSyncError):
    return {
      "errorClass": "connector",
      "diagnostic": f"ConnectorSyncError: {redact_diagnostic(str(error.code))}",
      **({"httpStatus": error.status} if error.status is not None else {}),
      "ebCode": error.code,
    }
  name = getattr(error, "js_name", None) or (type(error).__name__ if isinstance(error, BaseException) else "Error")
  if isinstance(error, BaseException) and name in ("Exception", "RuntimeError", "DatabaseError", "CashAccountRpcError"):
    name = "Error"
  message = str(error)
  return {"errorClass": "unknown", "diagnostic": redact_diagnostic(f"{name}: {message}")}


async def emit_bank_sync_failed(emit: Callable[[CoreEvent], Awaitable[None]], args: dict[str, Any]) -> None:
  """Emit bank_connection.sync_failed; a failed emit is logged, never raised. `args`: {connectionId, companyId,
  userId, bankName, status, trigger, error}."""
  failure = classify_bank_sync_failure(args["error"])
  try:
    provider = "accounted_connect" if connect.bank_connector_mode(args["companyId"]) else "enable_banking"
    await emit(
      event(
        BankConnectionSyncFailed(
          connection_id=args["connectionId"],
          bank_name=args.get("bankName"),
          provider=provider,
          trigger=args["trigger"],
          status=args["status"],
          error_class=failure["errorClass"],
          diagnostic=failure["diagnostic"],
          **{
            k: failure[src]
            for k, src in (
              ("http_status", "httpStatus"),
              ("eb_code", "ebCode"),
              ("cooldown_seconds", "cooldownSeconds"),
              ("bank_retry_after_seconds", "bankRetryAfterSeconds"),
            )
            if src in failure
          },
          user_id=args["userId"],
          company_id=args["companyId"],
        )
      )
    )
  except Exception as emit_error:
    log.warning("bank_connection.sync_failed could not be emitted", connectionId=args["connectionId"], trigger=args["trigger"], message=str(emit_error))
