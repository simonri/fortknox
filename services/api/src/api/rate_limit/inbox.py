"""Per-company rate limiter for document-inbox intake (port of lib/rate-limits/inbox.ts and of the
`check_and_increment_inbox_quota` RPC it called, db_objects disposition python_service).

Both windows are per company and counted in `inbox_rate_counters`:
  - MINUTE_MAX: only a script or a held upload button reaches it; the defense is against burst floods.
  - DAY_MAX: the backstop against slow drip abuse; a legitimate end-of-month batch is well under it.

The counters move on the caller's session (a savepoint), so they commit with the caller's transaction; the RPC
committed on its own. A failure of the check fails open: the limiter is defense in depth, and per-file size and
MIME checks still apply on the upload route.
"""

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.logging import Logger

log: Logger = structlog.get_logger("inbox-rate-limit")

MINUTE_MAX = 30
DAY_MAX = 500


@dataclass(frozen=True, slots=True)
class InboxLimitResult:
  ok: bool
  retry_after_sec: int | None = None
  scope: Literal["minute", "day"] | None = None


class QuotaUnauthorizedError(Exception):
  """The RPC's `RAISE ... USING ERRCODE = '42501'`."""

  sqlstate = "42501"


_BUMP = text("""
  INSERT INTO inbox_rate_counters (company_id, window_kind, window_key, count)
  VALUES (:company_id, :kind, :key, 1)
  ON CONFLICT (company_id, window_kind, window_key)
  DO UPDATE SET count = inbox_rate_counters.count + 1, updated_at = now()
  RETURNING count
""")
_UNBUMP = text("""
  UPDATE inbox_rate_counters SET count = count - 1
  WHERE company_id = :company_id AND window_kind = :kind AND window_key = :key
""")


async def check_and_increment_inbox_quota(session: AsyncSession, company_id: UUID, minute_max: int, day_max: int) -> dict[str, Any]:
  """Atomic per-company minute and day quota. A caller with a user in its context must be a member of the company
  (42501 otherwise); one without (the inbound mail and WhatsApp paths, Accounted's service role) is trusted.

  The RPC trusted a caller with no auth.uid() only as service_role or on a direct (non-authenticator) connection,
  which refused the one other uid-less caller it had: an anon-key client calling it through PostgREST. Fortknox has
  no such caller: the database is reached only through this service code, as the schema owner, so every caller
  is Accounted's trusted server path, and the uid-less rule reduces to `app.current_user_id() IS NULL`. That is the
  translation the baseline uses for the other numbering and quota RPCs (0003_reviewed_functions.sql, DECISIONS
  2026-11-15). A route that calls it with no signed-in user (the inbound mail and WhatsApp webhooks) does so as that
  trusted server path, as Accounted's service client did; the route decides who may reach it."""
  async with session.begin_nested():
    keys = (
      await session.execute(
        text("""
          SELECT to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI') AS minute_key,
                 to_char(now() AT TIME ZONE 'Europe/Stockholm', 'YYYY-MM-DD') AS day_key,
                 app.current_user_id() IS NULL
                   OR EXISTS (SELECT 1 FROM company_members WHERE user_id = app.current_user_id() AND company_id = :company_id) AS allowed
        """),
        {"company_id": company_id},
      )
    ).one()
    if not keys.allowed:
      raise QuotaUnauthorizedError(f"unauthorized: caller is not a member of company {company_id}")

    minute = {"company_id": company_id, "kind": "minute", "key": keys.minute_key}
    day = {"company_id": company_id, "kind": "day", "key": keys.day_key}

    minute_count = (await session.execute(_BUMP, minute)).scalar_one()
    if minute_count > minute_max:
      await session.execute(_UNBUMP, minute)
      return {"ok": False, "scope": "minute", "retry_after_sec": 60}

    day_count = (await session.execute(_BUMP, day)).scalar_one()
    if day_count > day_max:
      await session.execute(_UNBUMP, day)
      await session.execute(_UNBUMP, minute)
      return {"ok": False, "scope": "day", "retry_after_sec": 3600}

    return {"ok": True}


async def check_inbox_upload_rate_limit(session: AsyncSession, company_id: UUID) -> InboxLimitResult:
  try:
    data = await check_and_increment_inbox_quota(session, company_id, MINUTE_MAX, DAY_MAX)
  except Exception as error:
    # Fail open on infra error: better to accept an upload than to 500 a real user because Postgres blipped.
    log.error(  # noqa: TRY400 - the TS console.error, no traceback
      "[inbox-rate-limit] RPC failed:", error=repr(error)
    )
    return InboxLimitResult(ok=True)
  result = data or {"ok": True}
  return InboxLimitResult(ok=result["ok"], scope=result.get("scope"), retry_after_sec=result.get("retry_after_sec"))
