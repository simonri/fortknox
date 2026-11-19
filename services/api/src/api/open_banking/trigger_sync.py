"""Agent-triggered bank sync: the shared runner behind the v1 REST endpoint
POST /companies/{id}/bank-connections/{connectionId}/sync and the MCP tool gnubok_sync_bank (port of
src/extensions/general/enable-banking/lib/trigger-sync.ts, ported early by banking.api.03).

Deliberately narrower than the "Synka nu" route (api.open_banking.extension): the window is never caller-controlled
(the gap-aware incremental lookback, 7 to 90 days), and a connection that synced OR was attempted within
SYNC_COOLDOWN_MS answers with a cooldown instead of another paid Enable Banking round-trip. The attempt guard is the
durable lease on bank_connections.sync_lease_until, claimed with one conditional UPDATE, so an unattended agent loop
costs at most one sync per connection per cooldown window.

Failures are reported as codes, never raised, so each surface maps them to its own envelope (BANK_SYNC_*). A dead PSD2
session is flipped to 'expired' here as the web route does.

The extension registers this as its `triggerConnectionSync` service (lib/bank-sync/trigger-sync-contract.ts), which is
how core callers reach it. `input_` is the TS's TriggerSyncInput: {companyId, userId, connectionId, log, now?}.

Each Supabase call committed on its own; here the lease claim commits at once (the cron and the other syncs must see
it), and whatever the run wrote after it commits before the result is returned.
"""

import json
import re
import time
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.events.bus import event_bus
from api.events.types import TransactionSynced, event
from api.open_banking import sync_lease as lease
from api.open_banking.api_client import REAUTH_REQUIRED_MESSAGE, SYNC_FAILED_MESSAGE, AspspUnavailableError, ConnectorSyncError, SessionExpiredError
from api.open_banking.bank_sync import (
  BankSyncResultObsoleteError,
  is_bank_route_unresolved,
  is_bank_routing_conflict,
  persist_bank_route_needs_configuration,
  persist_bank_sync_failure,
  persist_bank_sync_result,
)
from api.open_banking.cron_plan import incremental_lookback_days, to_ms
from api.open_banking.rate_limit_message import retry_after_seconds
from api.open_banking.sync_all import sync_all_accounts
from api.open_banking.sync_failure_event import emit_bank_sync_failed
from api.open_banking.sync_lease import SYNC_COOLDOWN_MS

__all__ = ["SYNC_COOLDOWN_MS", "trigger_connection_sync"]

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z", re.IGNORECASE)
_DAY_MS = 24 * 60 * 60 * 1000


def _cooldown_result(connection_id: str, next_allowed: float, now: float) -> dict[str, Any]:
  return {
    "ok": False,
    "code": "BANK_SYNC_COOLDOWN",
    "connection_id": connection_id,
    "next_allowed_at": lease.iso_ms(next_allowed),
    "retry_after_seconds": retry_after_seconds(next_allowed, now),
  }


async def _data_only(session: AsyncSession, sql: str, params: dict[str, Any], *, many: bool = False) -> Any:
  """`const { data } = await ...`: the rows (or row), None on a database error (the TS read data only)."""
  try:
    async with session.begin_nested():
      result = (await session.execute(text(sql), params)).mappings()
      return [dict(r) for r in result.all()] if many else (dict(row) if (row := result.first()) is not None else None)
  except DBAPIError:
    return None


async def trigger_connection_sync(session: AsyncSession, input_: dict[str, Any]) -> dict[str, Any]:
  """triggerConnectionSync: a TriggerSyncResult, `{ok: True, ...}` or `{ok: False, code, connection_id, ...}`."""
  company_id: str = input_["companyId"]
  user_id: str = input_["userId"]
  connection_id: str = input_["connectionId"]
  log = input_["log"]
  now: float = input_["now"] if input_.get("now") is not None else float(int(time.time() * 1000))

  if not isinstance(connection_id, str) or not _UUID.match(connection_id):
    return {"ok": False, "code": "NOT_FOUND", "connection_id": connection_id}

  row = (
    (
      await session.execute(
        text(
          """SELECT id, company_id, bank_name, session_id, status, accounts_data, last_synced_at, error_message, sync_lease_until
             FROM bank_connections WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"""
        ),
        {"id": connection_id, "c": company_id},
      )
    )
    .mappings()
    .first()
  )
  if row is None:
    return {"ok": False, "code": "NOT_FOUND", "connection_id": connection_id}
  connection = dict(row)
  connection["id"] = str(connection["id"])

  # 'error' is retryable (a transient upstream failure parks the row there while the session is alive); 'expired' and
  # the pending states are not: they need the browser flow.
  if connection["status"] not in ("active", "error"):
    return {"ok": False, "code": "BANK_SYNC_NOT_ACTIVE", "connection_id": connection_id, "status": connection["status"]}

  # Both callers enforce membership before this runs, but this runner writes transactions and bills a bank call, so it
  # checks the caller's membership itself. Viewers get raw inserts only, as on the web route.
  membership = (
    (
      await session.execute(
        text("SELECT role FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid)"), {"c": company_id, "u": user_id}
      )
    )
    .mappings()
    .first()
  )
  if membership is None:
    return {"ok": False, "code": "NOT_FOUND", "connection_id": connection_id}
  is_viewer = membership["role"] == "viewer"

  # A lease held for hours is a bank rate-limit cooldown: say so instead of BANK_SYNC_COOLDOWN, whose "the data is
  # fresh" is untrue here.
  rate_limited_until = lease.rate_limit_hold_until(connection, now)
  if rate_limited_until is not None:
    return {
      "ok": False,
      "code": "BANK_RATE_LIMITED",
      "connection_id": connection_id,
      "status": connection["status"],
      "next_allowed_at": lease.iso_ms(rate_limited_until),
      "retry_after_seconds": retry_after_seconds(rate_limited_until, now),
    }

  # A successful sync (ours, the web button's or the cron's) within the window: the data is fresh.
  last_synced = to_ms(connection.get("last_synced_at")) if connection.get("last_synced_at") else None
  if last_synced is not None and now - last_synced < SYNC_COOLDOWN_MS:
    return _cooldown_result(connection_id, last_synced + SYNC_COOLDOWN_MS, now)
  # A lease still held from a recent ATTEMPT (success or failure): the cheap read-side answer before the write below.
  held_lease = to_ms(connection.get("sync_lease_until")) if connection.get("sync_lease_until") else None
  if held_lease is not None and held_lease > now:
    return _cooldown_result(connection_id, held_lease, now)

  stored = connection.get("accounts_data")
  if isinstance(stored, str):
    stored = json.loads(stored)
  all_accounts = [dict(a) for a in stored] if isinstance(stored, list) else []
  accounts = [a for a in all_accounts if a.get("enabled") is not False]
  if not accounts:
    return {"ok": False, "code": "BANK_SYNC_NO_ACCOUNTS", "connection_id": connection_id}

  # The durable, atomic cooldown claim (shared with the cron): two agent calls can never both reach the bank. The lease
  # stays for the full window whether the sync succeeds or fails: that IS the throttle.
  lease_until = now + SYNC_COOLDOWN_MS
  async with session.begin_nested():
    claimed = await lease.claim_sync_lease(session, connection_id, now)
  await session.commit()
  if not claimed:
    # Lost the race: another caller claimed between our read and this write. Its lease started at most a moment ago,
    # so ours is the honest estimate.
    log.info("agent-triggered bank sync: lease held by a concurrent caller", {"connectionId": connection_id})
    return _cooldown_result(connection_id, lease_until, now)

  try:
    return await _claimed_sync(session, connection, accounts, company_id, user_id, is_viewer, now, log)
  finally:
    await session.commit()


async def _claimed_sync(
  session: AsyncSession, connection: dict[str, Any], accounts: list[dict[str, Any]], company_id: str, user_id: str, is_viewer: bool, now: float, log: Any
) -> dict[str, Any]:
  connection_id = connection["id"]
  lookback_days = incremental_lookback_days(connection.get("last_synced_at"), now)
  to_date = lease.iso_ms(now).split("T")[0]
  from_date = lease.iso_ms(now - lookback_days * _DAY_MS).split("T")[0]
  sync_started_at = lease.iso_ms(now)

  try:
    # The same SIE-overlap guard as the web route and the cron: never auto-categorise into a range a completed SIE
    # import already covers.
    sie_overlap = await _data_only(
      session,
      """SELECT id FROM sie_imports WHERE company_id = CAST(:c AS uuid) AND status = 'completed'
          AND fiscal_year_end >= CAST(CAST(:f AS text) AS date) LIMIT 1""",
      {"c": company_id, "f": from_date},
    )
    sync_options: dict[str, Any] = {
      **({"skipAutoCategorization": True} if sie_overlap else {}),
      **({"rawInsertOnly": True} if is_viewer else {}),
      **({"strategy": "longest"} if lookback_days >= 30 else {}),
    }

    # No ingest function, as the TS passed `undefined`: syncAccountTransactions takes its default ingest path.
    results = await sync_all_accounts(session, company_id, user_id, connection_id, accounts, from_date, to_date, None, sync_options)
    imported = sum(r["imported"] for r in results)
    duplicates = sum(r["duplicates"] for r in results)

    synced_at = lease.iso_ms(time.time() * 1000)
    await persist_bank_sync_result(
      session,
      {
        "companyId": company_id,
        "connectionId": connection_id,
        "sessionId": connection.get("session_id"),
        "startedAt": sync_started_at,
        "completedAt": synced_at,
        "accounts": accounts,
      },
    )

    if imported > 0:
      synced_transactions = await _data_only(
        session,
        """SELECT * FROM transactions WHERE company_id = CAST(:c AS uuid) AND bank_connection_id = CAST(:b AS uuid)
            AND created_at >= CAST(CAST(:s AS text) AS timestamptz) ORDER BY created_at DESC LIMIT :n""",
        {"c": company_id, "b": connection_id, "s": sync_started_at, "n": imported},
        many=True,
      )
      if synced_transactions:
        await event_bus.emit(
          event(TransactionSynced(transactions=[pg_row(t) for t in synced_transactions], user_id=user_id, company_id=company_id)), session=session
        )

    log.info(
      "agent-triggered bank sync completed", {"connectionId": connection_id, "imported": imported, "duplicates": duplicates, "lookbackDays": lookback_days}
    )
    return {
      "ok": True,
      "connection_id": connection_id,
      "bank": connection.get("bank_name"),
      "imported": imported,
      "duplicates": duplicates,
      "from_date": from_date,
      "to_date": to_date,
      "last_synced_at": synced_at,
    }
  except Exception as error:
    return await _sync_failure(session, connection, company_id, user_id, sync_started_at, now, log, error)


async def _sync_failure(
  session: AsyncSession, connection: dict[str, Any], company_id: str, user_id: str, sync_started_at: str, now: float, log: Any, error: Exception
) -> dict[str, Any]:
  connection_id = connection["id"]

  async def emit(ev: Any) -> None:
    await event_bus.emit(ev, session=session)

  # One durable row per failed sync, whichever branch answers. status is the row's state after this handler.
  await emit_bank_sync_failed(
    emit,
    {
      "connectionId": connection_id,
      "companyId": company_id,
      "userId": user_id,
      "bankName": connection.get("bank_name"),
      "status": "expired" if isinstance(error, SessionExpiredError) else connection["status"],
      "trigger": "agent",
      "error": error,
    },
  )
  # A bank 429 keeps every path away for hours, not minutes. The row keeps its status, error_message and
  # last_synced_at: the consent is fine.
  cooldown_ms = await lease.apply_rate_limit_cooldown(session, {"id": connection_id, "session_id": connection.get("session_id")}, error, now)
  if cooldown_ms is not None:
    log.warn("agent-triggered bank sync: bank rate limit", {"connectionId": connection_id, "cooldownMs": cooldown_ms})
    return {
      "ok": False,
      "code": "BANK_RATE_LIMITED",
      "connection_id": connection_id,
      "status": connection["status"],
      "next_allowed_at": lease.iso_ms(now + cooldown_ms),
      "retry_after_seconds": retry_after_seconds(now + cooldown_ms, now),
    }

  if isinstance(error, SessionExpiredError):
    log.warn("agent-triggered bank sync: session expired", {"connectionId": connection_id})
    await persist_bank_sync_failure(
      session,
      {
        "companyId": company_id,
        "connectionId": connection_id,
        "sessionId": connection.get("session_id"),
        "startedAt": sync_started_at,
        "status": "expired",
        "message": REAUTH_REQUIRED_MESSAGE,
      },
    )
    return {"ok": False, "code": "BANK_SESSION_EXPIRED", "connection_id": connection_id, "status": "expired"}

  if isinstance(error, AspspUnavailableError):
    # The bank is refusing right now: retryable, not a dead session, not a broken row (#2202).
    log.warn(
      "agent-triggered bank sync: bank unavailable",
      {"connectionId": connection_id, "reason": error.reason, "dateFrom": error.date_from, "status": error.status},
    )
    return {"ok": False, "code": "BANK_SYNC_FAILED", "connection_id": connection_id, "status": connection["status"]}

  if isinstance(error, ConnectorSyncError):
    # The connector hop failed: the same treatment. The session is fine and the row is left alone.
    log.warn(
      "agent-triggered bank sync: connector hop failed", {"connectionId": connection_id, "code": error.code, "status": error.status, "issues": error.issues}
    )
    return {"ok": False, "code": "BANK_SYNC_FAILED", "connection_id": connection_id, "status": connection["status"]}

  # Retrying never fixes a stale account selection: store the picker advice on the row (status unchanged).
  if is_bank_route_unresolved(error):
    try:
      await persist_bank_route_needs_configuration(session, {"companyId": company_id, "connectionId": connection_id})
    except Exception as persist_error:
      log.warn("agent-triggered bank sync: could not store the account selection advice", {"connectionId": connection_id, "message": str(persist_error)})

  log.error("agent-triggered bank sync failed", {"connectionId": connection_id, "message": str(error), "name": type(error).__name__})
  if connection["status"] == "error" and not isinstance(error, BankSyncResultObsoleteError) and not is_bank_routing_conflict(error):
    await persist_bank_sync_failure(
      session,
      {
        "companyId": company_id,
        "connectionId": connection_id,
        "sessionId": connection.get("session_id"),
        "startedAt": sync_started_at,
        "status": "error",
        "message": SYNC_FAILED_MESSAGE,
      },
    )
  return {"ok": False, "code": "BANK_SYNC_FAILED", "connection_id": connection_id, "status": connection["status"]}
