"""Cron authentication and failure reporting (port of src/lib/auth/cron.ts, ported early by auth.api.01).

Fortknox's crons are Dramatiq actors fired by APScheduler (PLAN 4.5), so no HTTP cron route asks
`verify_cron_secret` any more; it is kept, with FORTKNOX_CRON_SECRET, for anything that still has to admit a
scheduler over HTTP, and its reporting half is what the actors use: a failure is reported to the observability sink
at once (threshold 1), at most once per (operation, kind) per 15 minutes, with the streak as context, and never
raises into the job it monitors. The state is in-process (per worker), a storm damper and nothing more.
"""

import hashlib
import hmac
import math
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Literal

from fastapi.responses import JSONResponse

from api.common.observability.sink import capture_exception, capture_message

# At most one report per operation+kind per window. Damps event storms.
CRON_REPORT_THROTTLE_MS = 15 * 60 * 1000

# Consecutive failures before reporting. 1 = report the first failure.
CRON_REPORT_FAILURE_THRESHOLD = 1

# Upper bound on tracked keys.
MAX_TRACKED_CRON_KEYS = 200

type CronFailureKind = Literal["auth", "run", "item"]


@dataclass
class _CronReportState:
  consecutive_failures: int = 0
  last_report_at: float | None = None


_cron_report_state: OrderedDict[str, _CronReportState] = OrderedDict()


def _now_ms() -> float:
  return time.time() * 1000


def should_report_cron_failure(
  *, consecutive_failures: int, last_report_at: float | None, threshold: int | None = None, throttle_ms: float | None = None, now: float | None = None
) -> bool:
  """Pure predicate: report once the streak reaches the threshold, at most once per throttle window."""
  threshold = CRON_REPORT_FAILURE_THRESHOLD if threshold is None else threshold
  throttle_ms = CRON_REPORT_THROTTLE_MS if throttle_ms is None else throttle_ms
  now = _now_ms() if now is None else now

  if consecutive_failures < threshold:
    return False
  return not (last_report_at is not None and math.isfinite(last_report_at) and now - last_report_at < throttle_ms)


def report_cron_failure(
  operation: str,
  *,
  kind: CronFailureKind = "run",
  status: int | None = None,
  reason: str | None = None,
  error: BaseException | None = None,
  request_id: str | None = None,
  items_total: int | None = None,
  items_failed: int | None = None,
  context: dict[str, Any] | None = None,
  threshold: int | None = None,
  throttle_ms: float | None = None,
  now: float | None = None,
) -> None:
  """Report a non-2xx cron outcome to the observability sink. Best-effort: swallows everything."""
  try:
    key = f"{operation}:{kind}"
    current = _now_ms() if now is None else now

    if key not in _cron_report_state and len(_cron_report_state) >= MAX_TRACKED_CRON_KEYS:
      # Evict the oldest entry only: a wholesale clear would re-report a storm in progress.
      _cron_report_state.popitem(last=False)

    state = _cron_report_state.get(key) or _CronReportState()
    state.consecutive_failures += 1
    _cron_report_state[key] = state

    if not should_report_cron_failure(
      consecutive_failures=state.consecutive_failures, last_report_at=state.last_report_at, threshold=threshold, throttle_ms=throttle_ms, now=current
    ):
      return

    state.last_report_at = current

    event: dict[str, Any] = {
      **(context or {}),
      "cron": True,
      "alert": True,
      "operation": operation,
      "cronKind": kind,
      "consecutiveFailures": state.consecutive_failures,
    }
    if status is not None:
      event["status"] = status
    if reason is not None:
      event["reason"] = reason
    if request_id is not None:
      event["requestId"] = request_id
    if items_total is not None:
      event["itemsTotal"] = items_total
    if items_failed is not None:
      event["itemsFailed"] = items_failed

    if error is not None:
      capture_exception(error, event)
    else:
      capture_message(f"cron failed: {operation}", "error", event)
  except Exception:
    pass


def report_cron_success(operation: str, kind: CronFailureKind = "run") -> None:
  """Clear the failure streak for an operation after a good run. Never raises."""
  _cron_report_state.pop(f"{operation}:{kind}", None)


def reset_cron_reporting_state() -> None:
  """Test helper: drop all in-process throttle and streak state."""
  _cron_report_state.clear()


def _deny_cron(path: str, operation: str | None, report: bool, reason: str) -> JSONResponse:
  if report:
    report_cron_failure(operation or path or "unknown", kind="auth", status=401, reason=reason)
  return JSONResponse({"error": "Unauthorized"}, status_code=401)


def verify_cron_secret(authorization: str | None, path: str, *, operation: str | None = None, report: bool = True) -> JSONResponse | None:
  """None when `Authorization: Bearer <CRON_SECRET>` (or the bare secret) matches in constant time, else a 401
  `{"error": "Unauthorized"}`; each refusal is reported (secret_not_configured | missing_authorization |
  token_mismatch) unless report=False, and a success clears the auth streak. `path` is the request's pathname,
  the default reporting key."""
  from api.settings import settings

  cron_secret = settings.CRON_SECRET
  if not cron_secret:
    return _deny_cron(path, operation, report, "secret_not_configured")
  if not authorization:
    return _deny_cron(path, operation, report, "missing_authorization")

  token = authorization[7:] if authorization.startswith("Bearer ") else authorization

  # Hash both so the comparison is over equal lengths.
  token_hash = hashlib.sha256(token.encode()).digest()
  secret_hash = hashlib.sha256(cron_secret.encode()).digest()
  if not hmac.compare_digest(token_hash, secret_hash):
    return _deny_cron(path, operation, report, "token_mismatch")

  if report:
    report_cron_success(operation or path or "unknown", "auth")
  return None
