"""Public platform probes and the client telemetry sink: GET /health, GET /version, POST /log (ports of
src/app/api/{health,version,log}/route.ts). All unauthenticated."""

import asyncio
import time
from datetime import UTC, datetime
from typing import Any

import structlog
from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_stringify, json_parse
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.logging import Logger
from api.postgres import DBSession
from api.reports.service import record_app_release
from api.settings import settings

router = APIRouter(tags=["platform"])

# lib/logger.ts createLogger: the record (clientMessage and extra included) is PII-redacted by the logger itself.
health_log = create_logger("health")
client_log = create_logger("onboarding-client")
version_log: Logger = structlog.get_logger("version")


def app_version() -> str | None:
  """The running build (reports' currentAppVersion: the commit SHA's first 12 characters), None off a deploy. The
  deployed commit is FORTKNOX_RELEASE where Accounted read VERCEL_GIT_COMMIT_SHA."""
  sha = settings.RELEASE
  return sha[:12] if sha else None


# ── GET /health ─────────────────────────────────────────────────────────────────────────────────────────────────

CACHE_TTL_SECONDS = 5.0

# One cached result per process: Docker's healthcheck polls every 30 s and always gets fresh data, while a public
# flood (several requests a second) is served from memory and never reaches Postgres. Concurrent cache misses share
# one in-flight check, so the worst case is one DB query per CACHE_TTL_SECONDS whatever the burst rate.
_cached: tuple[float, dict[str, Any], int] | None = None
_pending: asyncio.Task[tuple[dict[str, Any], int]] | None = None


def _health_body(status: str) -> dict[str, Any]:
  # Build identifier so operators can tell which deploy answered; '1.0.0' for builds without one, so Docker
  # healthchecks keep a stable value.
  timestamp = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
  return {"status": status, "timestamp": timestamp, "version": app_version() or "1.0.0"}


async def _run_health_check(session: AsyncSession) -> tuple[dict[str, Any], int]:
  """Error details are logged server-side only, never echoed (Postgres error text on a public endpoint), and only
  the code and message: raw error objects can carry schema names, table names or query fragments."""
  try:
    async with session.begin_nested():
      await session.execute(text("SELECT id FROM fiscal_periods LIMIT 1"))
  except Exception as e:
    orig = getattr(e, "orig", None)
    cause = getattr(orig, "__cause__", None) or orig
    code = getattr(cause, "sqlstate", None)
    if code is not None:
      health_log.error("Database health check failed", {"errCode": code, "errMessage": str(cause)})
    else:
      health_log.error("Health check unexpected error", {"errName": type(e).__name__, "errMessage": str(e), "errCode": None})
    return _health_body("unhealthy"), 503
  return _health_body("healthy"), 200


async def _run_and_cache(session: AsyncSession, now: float) -> tuple[dict[str, Any], int]:
  global _cached
  body, status = await _run_health_check(session)
  _cached = (now + CACHE_TTL_SECONDS, body, status)
  return body, status


def reset_health_cache() -> None:
  global _cached, _pending
  _cached = None
  _pending = None


@router.get("/health", summary="Public health check")
async def health(session: DBSession) -> JSONResponse:
  """Public health check (no auth). Cached for 5 s so flood traffic does not hammer Postgres."""
  global _pending
  now = time.monotonic()
  if _cached is not None and _cached[0] > now:
    return JSONResponse(_cached[1], status_code=_cached[2])

  in_flight = _pending
  if in_flight is None:
    in_flight = _pending = asyncio.ensure_future(_run_and_cache(session, now))
  try:
    body, status = await asyncio.shield(in_flight)
  finally:
    if _pending is in_flight:
      _pending = None
  return JSONResponse(body, status_code=status)


# ── GET /version ────────────────────────────────────────────────────────────────────────────────────────────────


async def _record_release(version: str) -> None:
  try:
    await record_app_release(version)
  except PortStub:
    version_log.debug("app release not recorded: reports is not ported yet", version=version)


@router.get("/version", summary="Build version probe")
async def version(background: BackgroundTasks) -> JSONResponse:
  """The commit the API was built from, so a deploy can be verified from outside ("is the fix live?"); empty off a
  deploy. Never cached.

  Side effect (behandlingshistorik, BFNAR 2013:2 p. 9.16): the first request a new build answers dates that version
  in `app_releases`. Every open tab polls this route, so a new deploy is registered within seconds; it runs after the
  response, and the recorder is a guarded no-op afterwards."""
  build_id = settings.RELEASE
  if build_id:
    background.add_task(_record_release, build_id)
  return JSONResponse({"id": build_id}, headers={"Cache-Control": "no-store"})


# ── POST /log ───────────────────────────────────────────────────────────────────────────────────────────────────

# An UNAUTHENTICATED client telemetry sink, called from the browser during onboarding, before a session
# necessarily exists. Abuse is bounded by a per-/24 rate limit (30 a minute, api.rate_limit) and size caps on the
# client-supplied fields.
MAX_MESSAGE_LEN = 2000
MAX_EXTRA_BYTES = 8000


def _utf16_slice(value: str, end: int) -> str:
  return value.encode("utf-16-le", "surrogatepass")[: end * 2].decode("utf-16-le", "surrogatepass")


def _utf16_len(value: str) -> int:
  return len(value.encode("utf-16-le", "surrogatepass")) // 2


@router.post("/log", summary="Client telemetry sink", include_in_schema=False)
async def client_log_sink(request: Request) -> JSONResponse:
  try:
    body = json_parse(await request.body())  # request.json(): NaN and Infinity are not JSON

    # Bound the client-supplied fields before logging. The shape is coerced rather than rejected: dropping a
    # malformed error report would lose the telemetry this endpoint exists to capture.
    fields = body if isinstance(body, dict) else {}
    raw_message = fields.get("message")
    message = _utf16_slice(raw_message, MAX_MESSAGE_LEN) if isinstance(raw_message, str) else "client onboarding error"
    has_extra = "extra" in fields
    extra = fields.get("extra")
    if has_extra:
      try:
        if _utf16_len(js_stringify(extra)) > MAX_EXTRA_BYTES:
          extra = {"truncated": True}
      except (TypeError, ValueError, RecursionError):
        has_extra = False  # not serializable: drop it
        extra = None

    # warn, never error: this is client-supplied telemetry (mostly form validation misses), and client input must
    # not be able to emit error-level lines. Through create_logger, so message and extra are PII-redacted
    # (lib/logger.ts REDACT_KEYS) by the logger itself before they reach the logs.
    client_log.warn("client onboarding error", {"clientMessage": message, **({"extra": extra} if has_extra else {})})
    return JSONResponse({"ok": True})
  except Exception:
    return JSONResponse({"ok": False}, status_code=400)
