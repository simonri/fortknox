"""The unattended side of connections made through Open Payments (port of src/lib/bank-feed/cron.ts, and the stub of
src/lib/bank-feed/unended-consents.ts, banking.api.12, the nightly retry of consents a bank did not end).

There are no webhooks, so a cron polls every ten minutes. Each run, in order:

1. removes consent attempts nobody finished: a pending row whose attempt started more than an hour ago, unless a second
   signatory is still to sign (partially_authorised stays, however old);
2. marks connections whose consent has run out 'expired' (through persist_bank_sync_failure for synced rows) and sends the
   consent expiry mail; a consent inside its last RENEWAL_NOTICE_DAYS gets that mail once beforehand, with the deep link
   that opens Kopplingar in renew mode, unless a renewal is already in flight;
3. syncs the connections whose turn it is: the day is cut into 144 ten-minute windows and every connection owns two of
   them, twelve hours apart, chosen from its id (sync_slot_of), so the fetching is spread over the day. A connection is
   synced when its window comes round, it was last synced more than SYNC_DUE_AFTER_MS ago or never, its lease is free, and
   its company is admitted (listed, or holding bank_sync when the switch is *). One that missed its window is caught up once
   it is CATCHUP_AFTER_MS old, a few per run, so a recovery never turns into a burst either. Banks run in parallel but one
   connection at a time per bank.

Open Payments allows four unattended reads per account and day and asks that they are spread out; two windows a day leave
room for "Synka nu" and the first import.

Accounted's statements each committed on their own. Here the run commits after the sweep and after every connection it
expires or mails, and every sync has a session of its own.
"""

import math
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.cash_accounts.mirror_card_account import is_synced_account
from api.common.concurrency import map_with_concurrency
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.settings import settings
from api.transactions import bank_consent_expiry_notification, bank_feed_connect, bank_feed_feed, bank_sync_failure
from api.transactions.bank_aggregator import OPEN_PAYMENTS_AGGREGATOR
from api.transactions.bank_feed_connect import AIS_CONNECT_TIMEOUT_MS, AIS_SYNC_TIMEOUT_MS
from api.transactions.bank_feed_door import bank_feed_pilot_admits
from api.transactions.bank_feed_feed import CONSENT_EXPIRED_MESSAGE
from api.transactions.bank_feed_lease import SYNC_DUE_AFTER_MS

feed_log = create_logger("bank-feed/feed")
"""The feed runner's (message, meta) logger; the run's own `log` is structlog's."""

type SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]

STALE_ATTEMPT_MS = 60 * 60 * 1000
CRON_CONCURRENCY = 4
"""Banks synced in parallel; within one bank the connections go one at a time."""
CRON_ROUTE_LIMIT_MS = 300_000
"""The run's limit (the schedule's max_duration_seconds)."""
ACCOUNT_STORE_MARGIN_MS = 20_000
"""What one account needs after its reads: archive, ingest, the result and the announcement."""
CRON_TIME_BUDGET_MS = CRON_ROUTE_LIMIT_MS - AIS_SYNC_TIMEOUT_MS - AIS_CONNECT_TIMEOUT_MS - ACCOUNT_STORE_MARGIN_MS
"""No sync starts, and no account is read, later than this into the run, counted from its start. One account is a
transactions read, then archive and ingest, then a balance read when the stored one is old: the account started last still
ends inside the limit. What is left is caught up in a later window."""
STUCK_AFTER_MS = 48 * 60 * 60 * 1000
"""An active connection this long without a sync is reported, and again every day it stays so."""
SYNC_WINDOW_MS = 10 * 60 * 1000
WINDOWS_PER_DAY = 144
SYNC_SLOTS = WINDOWS_PER_DAY // 2
CATCHUP_AFTER_MS = 14 * 60 * 60 * 1000
"""A connection this long without a sync is taken even outside its window."""
CATCHUP_PER_RUN = 5
RENEWAL_NOTICE_DAYS = 14
"""The renewal mail goes out this many days before the consent runs out: the window the Kopplingar row turns ochre in."""
_DAY_MS = 24 * 60 * 60 * 1000


def renewal_deep_link(base_url: str, connection_id: str) -> str:
  """renewalDeepLink: Kopplingar opens Koppla banken in renew mode for this connection."""
  return f"{base_url}/settings/connections?bank_connect={quote(connection_id, safe="!'()*-._~")}&renew=1"


def sync_slot_of(connection_id: str) -> int:
  """syncSlotOf: the slot (0 to 71) a connection owns, from its id alone, so it never moves."""
  value = 0
  for char in connection_id:
    value = (value * 31 + ord(char)) & 0xFFFFFFFF
  return value % SYNC_SLOTS


def sync_window_of(now: float) -> int:
  """syncWindowOf: the ten-minute window (0 to 143) of a moment, in UTC."""
  return math.floor((now % _DAY_MS) / SYNC_WINDOW_MS)


def is_scheduled_now(connection_id: str, now: float) -> bool:
  """isScheduledNow: whether this moment falls in one of the connection's two windows."""
  return sync_window_of(now) % SYNC_SLOTS == sync_slot_of(connection_id)


def next_scheduled_time(connection_id: str, from_: float) -> float:
  """nextScheduledTime: the first moment at or after `from_` inside one of the connection's windows (tests, operators)."""
  window_start = from_ - from_ % SYNC_WINDOW_MS
  for i in range(SYNC_SLOTS):
    candidate = window_start + i * SYNC_WINDOW_MS
    if is_scheduled_now(connection_id, candidate):
      return max(candidate, from_)
  return from_


def _lineage_key(row: dict[str, Any]) -> tuple[str, str]:
  """Rows of one company at one bank are one connection lineage: a newer row is the renewal of an older one."""
  return row["company_id"], _bank_key(row)


def _bank_key(row: dict[str, Any]) -> str:
  if row["bic"] is not None:
    return row["bic"]
  return row["bank_name"] if row["bank_name"] is not None else "unknown"


def _ms(value: str) -> float:
  return datetime.fromisoformat(value).timestamp() * 1000


def _utc(ms: float) -> datetime:
  return datetime.fromtimestamp(ms / 1000, UTC)


async def _remove_stale_attempts(session: AsyncSession, log: Any, now: float) -> tuple[list[dict[str, Any]], int]:
  """Step 1. Nothing points at an abandoned attempt's consent; the bank lets it lapse. Answers the pending rows that are
  not stale, and how many were removed."""
  rows = await session.execute(
    text("""
      SELECT id, company_id, bic, bank_name, created_at, consent_attempt FROM bank_connections
      WHERE aggregator = :aggregator AND status = 'pending'
    """),
    {"aggregator": OPEN_PAYMENTS_AGGREGATOR},
  )
  signing: list[dict[str, Any]] = []
  stale: list[str] = []
  for row in (pg_row(r) for r in rows.mappings()):
    attempt = row["consent_attempt"] or {}
    started_at = attempt.get("started_at") or row["created_at"]
    if attempt.get("state") != "partially_authorised" and _ms(started_at) < now - STALE_ATTEMPT_MS:
      stale.append(row["id"])
    else:
      signing.append(row)
  removed = 0
  if stale:
    try:
      async with session.begin_nested():
        deleted = await session.execute(
          text("""
            DELETE FROM bank_connections
            WHERE id = ANY(CAST(:ids AS uuid[])) AND aggregator = :aggregator AND status = 'pending' RETURNING id
          """),
          {"ids": stale, "aggregator": OPEN_PAYMENTS_AGGREGATOR},
        )
        removed = len(deleted.all())
    except DBAPIError as error:
      log.error("open payments cron: stale attempts not removed", message=str(error.orig))  # noqa: TRY400 - logged as the TS log.error did
  return signing, removed


async def _load_connections(session: AsyncSession) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT id, company_id, user_id, bank_name, bic, status, session_id, consent_expires, last_synced_at, last_expiry_notification_at,
             sync_lease_until, created_at, accounts_data, consent_attempt
      FROM bank_connections
      WHERE aggregator = :aggregator AND status IN ('active', 'error', 'pending_selection') AND superseded_by IS NULL
      ORDER BY last_synced_at ASC NULLS FIRST
    """),
    {"aggregator": OPEN_PAYMENTS_AGGREGATOR},
  )
  return [pg_row(r) for r in rows.mappings()]


async def _mark_expired(session: AsyncSession, connection: dict[str, Any], now: float) -> bool:
  if connection["status"] == "pending_selection":
    try:
      async with session.begin_nested():
        marked = await session.execute(
          text("""
            UPDATE bank_connections SET status = 'expired', error_message = :message
            WHERE id = CAST(:id AS uuid) AND aggregator = :aggregator AND status = 'pending_selection' RETURNING id
          """),
          {"message": CONSENT_EXPIRED_MESSAGE, "id": connection["id"], "aggregator": OPEN_PAYMENTS_AGGREGATOR},
        )
        return len(marked.all()) == 1
    except DBAPIError:
      return False
  try:
    return await bank_sync_failure.persist_bank_sync_failure(
      session,
      {
        "companyId": connection["company_id"],
        "connectionId": connection["id"],
        "sessionId": connection["session_id"],
        "startedAt": _utc(now).isoformat(),
        "status": "expired",
        "message": CONSENT_EXPIRED_MESSAGE,
      },
    )
  except Exception:
    return False


async def _expire_and_notify(
  session: AsyncSession, connections: list[dict[str, Any]], signing: list[dict[str, Any]], now: float, base_url: str, result: dict[str, Any]
) -> list[dict[str, Any]]:
  """Step 2: consents that have run out, and the ones about to. Answers the connections whose consent lives."""
  # A renewal in flight: a younger row of the same company at the same bank, signing or already live.
  lineages: dict[tuple[str, str], list[float]] = {}
  for row in [*signing, *connections]:
    lineages.setdefault(_lineage_key(row), []).append(_ms(row["created_at"]))

  live: list[dict[str, Any]] = []
  for connection in connections:
    expires = _ms(connection["consent_expires"]) if connection["consent_expires"] else math.inf
    if expires > now:
      live.append(connection)
      # Once, inside the last two weeks, to a connection nobody has renewed yet. last_expiry_notification_at is the once
      # (and the mail's own 48 h cooldown); the expiry mail after it passes that cooldown anyway.
      if (
        connection["status"] in ("active", "error")
        and expires - now <= RENEWAL_NOTICE_DAYS * _DAY_MS
        and not connection["last_expiry_notification_at"]
        and not any(other > _ms(connection["created_at"]) for other in lineages[_lineage_key(connection)])
      ):
        await bank_consent_expiry_notification.send_consent_expiry_notification(
          session, connection, math.ceil((expires - now) / _DAY_MS), False, base_url, renewal_url=renewal_deep_link(base_url, connection["id"])
        )
        await session.commit()
        result["renewalNoticed"] += 1
    elif await _mark_expired(session, connection, now):
      result["expired"] += 1
      await session.commit()
      await bank_consent_expiry_notification.send_consent_expiry_notification(session, connection, 0, True, base_url)
      await session.commit()
  return live


def _report_when_stuck(connection: dict[str, Any], synced: float | None, now: float, log: Any) -> bool:
  """A connection the cron is meant to read that has gone STUCK_AFTER_MS without a sync: a bank that keeps answering
  unavailable, a hold renewed every six hours; each retry only warns. Reported in the ten-minute window its age passes the
  mark, and in that same window of every day after: once a day, not once a run, and a run that is skipped or fails costs a
  day, never the report. A connection that never synced counts from when it was made."""
  stuck_at = (synced if synced is not None else _ms(connection["created_at"])) + STUCK_AFTER_MS
  windows_past_mark = math.floor(now / SYNC_WINDOW_MS) - math.floor(stuck_at / SYNC_WINDOW_MS)
  if connection["status"] != "active" or windows_past_mark < 0 or windows_past_mark % WINDOWS_PER_DAY != 0:
    return False
  log.error(
    "open payments connection has not synced for 48 hours or more",
    connectionId=connection["id"],
    companyId=connection["company_id"],
    bank=connection["bank_name"],
    lastSyncedAt=connection["last_synced_at"],
    daysPastMark=windows_past_mark // WINDOWS_PER_DAY,
    leaseUntil=connection["sync_lease_until"],
  )
  return True


def _due_connections(live: list[dict[str, Any]], entitled: set[str], now: float, log: Any, result: dict[str, Any]) -> list[dict[str, Any]]:
  skipped = result["skipped"]
  due: list[dict[str, Any]] = []
  catch_up: list[dict[str, Any]] = []
  for connection in live:
    admitted = bank_feed_pilot_admits(connection["company_id"])
    if admitted == "no":
      skipped["notAdmitted"] += 1
      continue
    if admitted == "with_capability" and connection["company_id"] not in entitled:
      skipped["notEntitled"] += 1
      continue
    if not any(is_synced_account(a) for a in connection["accounts_data"] or []):
      skipped["noAccounts"] += 1
      continue
    synced = _ms(connection["last_synced_at"]) if connection["last_synced_at"] else None
    if _report_when_stuck(connection, synced, now, log):
      result["stuck"] += 1
    if synced is not None and now - synced < SYNC_DUE_AFTER_MS:
      skipped["fresh"] += 1
    elif connection["sync_lease_until"] and _ms(connection["sync_lease_until"]) > now:
      skipped["leased"] += 1
    elif is_scheduled_now(connection["id"], now):
      due.append(connection)
    # Outside its window: taken only when it has waited long enough to count as missed, and only a few per run. The rows
    # arrive oldest sync first.
    elif (synced is None or now - synced >= CATCHUP_AFTER_MS) and len(catch_up) < CATCHUP_PER_RUN:
      catch_up.append(connection)
    else:
      skipped["notScheduled"] += 1
  result["caughtUp"] = len(catch_up)
  return [*due, *catch_up]


async def run_open_payments_cron(
  sessions: SessionFactory, log: Any, *, started_at: float | None = None, now: float | None = None, base_url: str | None = None
) -> dict[str, Any]:
  """runOpenPaymentsCron: the run's summary, the TS's keys. `started_at` (epoch ms) is when the run started: the time budget
  counts from there, steps 1 and 2 included. `enrichedUpdated` counts the stored rows the re-reads updated with the bank's
  daily enrichment, `windowEnriched` the synced connections whose window carried today's, did not, or whose bank said
  nothing."""
  deadline_ms = (time.time() * 1000 if started_at is None else started_at) + CRON_TIME_BUDGET_MS
  now = time.time() * 1000 if now is None else now
  base_url = base_url if base_url is not None else settings.FRONTEND_BASE_URL or "http://localhost:3000"
  result: dict[str, Any] = {
    "connector": False,
    "staleAttemptsRemoved": 0,
    "expired": 0,
    "renewalNoticed": 0,
    "due": 0,
    "synced": 0,
    "failed": 0,
    "skipped": {"notAdmitted": 0, "notEntitled": 0, "noAccounts": 0, "fresh": 0, "leased": 0, "notScheduled": 0, "budget": 0},
    "caughtUp": 0,
    "stuck": 0,
    "enrichedUpdated": 0,
    "windowEnriched": {"yes": 0, "no": 0, "unknown": 0},
  }

  async with sessions() as session:
    signing, result["staleAttemptsRemoved"] = await _remove_stale_attempts(session, log, now)
    await session.commit()
    live = await _expire_and_notify(session, await _load_connections(session), signing, now, base_url, result)

    connect = bank_feed_connect.get_bank_feed_connect()
    if connect is None:
      return result
    result["connector"] = True
    syncable = [c for c in live if c["status"] in ("active", "error")]
    entitled = await capabilities.get_company_ids_with_capability(session, [c["company_id"] for c in syncable], CAPABILITY.bank_sync)
  due = _due_connections(syncable, entitled, now, log, result)
  result["due"] = len(due)

  # A burst at one bank is what trips its rate limit, not the total. Keyed by BIC: a sparbank connection carries the
  # sparbank's name but is read through Swedbank's API (SWEDSESS), so several sparbanker are one bank here.
  by_bank: dict[str, list[dict[str, Any]]] = {}
  for connection in due:
    by_bank.setdefault(_bank_key(connection), []).append(connection)

  async def sync(connection: dict[str, Any]) -> None:
    try:
      async with sessions() as session:
        outcome = await bank_feed_feed.run_open_payments_sync(
          session,
          {
            "companyId": connection["company_id"],
            "userId": connection["user_id"],
            "connectionId": connection["id"],
            "log": feed_log,
            "trigger": "cron",
            "unattended": True,
            "connect": connect,
            "deadlineMs": deadline_ms,
          },
        )
        await session.commit()
    except Exception as error:
      result["failed"] += 1
      log.error("open payments cron sync threw", connectionId=connection["id"], message=str(error))  # noqa: TRY400 - as the TS log.error
      return
    if outcome["ok"]:
      result["synced"] += 1
      result["enrichedUpdated"] += outcome.get("enriched_updated") or 0
      enriched = outcome.get("window_enriched")
      result["windowEnriched"]["yes" if enriched is True else "no" if enriched is False else "unknown"] += 1
    elif outcome.get("deadline_reached"):
      # Stopped between two accounts: not a failure, and not stamped as synced, so it is still due and caught up like the
      # ones not started.
      result["skipped"]["budget"] += 1
    else:
      result["failed"] += 1

  async def sync_bank(group: list[dict[str, Any]], _index: int) -> None:
    for connection in group:
      if time.time() * 1000 >= deadline_ms:
        result["skipped"]["budget"] += 1
      else:
        await sync(connection)

  await map_with_concurrency(list(by_bank.values()), CRON_CONCURRENCY, sync_bank)
  return result


async def run_unended_consent_cron(sessions: SessionFactory, log: Any) -> dict[str, Any]:
  """`{skipped, reason?, held, attempted, ended, alreadyEnded, kept, busy, errored, deferred}`. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bank-feed/unended-consents.ts:runUnendedConsentCron")
