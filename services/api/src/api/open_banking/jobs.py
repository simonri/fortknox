"""The Enable Banking crons (PLAN 4.5), Dramatiq actors replacing their placeholders in api.worker.cron_placeholders.

- `open_banking.health_probe` (30 4 * * *): the daily session health probe (port of
  src/app/api/extensions/enable-banking/health-probe/cron/route.ts, banking.api.01).

A session killed bank-side (several ASPSPs drop the previous AIS session when the same PSU authorizes again) used to
keep rendering as healthy until a transaction fetch failed; connections the sync cron skips and connections parked in
'pending_selection' were never checked. The probe asks Enable Banking about each session once (sessions are shared
across companies) and expires every connection on a dead one. A session a sync proved alive in the last 24 hours is
not probed.

No CRON_SECRET and no maxDuration: a run is an actor, its JSON summary the return value. Cross-company by design.
"""

import asyncio
import contextlib
import math
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.cash_accounts.mirror_card_account import is_synced_account
from api.common.concurrency import map_with_concurrency
from api.common.cron_context import CronContext, with_cron_context
from api.common.db import DBContext, db_context, set_session_context
from api.common.fetch_with_timeout import is_timeout_error
from api.common.logger import create_logger
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.companies.scoping import clear_scope, scope_session
from api.events.bus import event_bus
from api.integrations.context_factory import ExtensionServices
from api.open_banking import api_client, cron_plan, sync_all, sync_failure_event, sync_lease
from api.open_banking.consent_expiry_notification import send_consent_expiry_notification
from api.open_banking.provider_circuit import ProviderCircuit, is_credential_rejection_error
from api.open_banking.run_connection_sync import run_connection_sync
from api.settings import settings
from api.transactions import bank_sync
from api.transactions.bank_aggregator import ENABLE_BANKING_AGGREGATOR
from api.transactions.bank_feed_switch_campaign import enable_banking_sunset
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

_job_log = structlog.get_logger("enable-banking")

PROBE_BUDGET_S = 280
PROVEN_ALIVE_S = 24 * 60 * 60

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))


def _ts(value: Any) -> float | None:
  if value is None:
    return None
  if isinstance(value, datetime):
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp()
  return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


async def run_health_probe(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  # The Enable Banking feed is over: a probe would only spend a call at a provider that is gone, and a 'dead' verdict
  # would tell the person to renew a consent nobody can use. The rows keep their state.
  if enable_banking_sunset():
    ctx.log.info("enable banking sunset: session probe skipped")
    return {"sunset": True, "candidates": 0, "sessions": 0, "probed": 0, "probedDead": 0, "probeResults": []}

  start = time.monotonic()
  now = time.time()
  base_url = settings.FRONTEND_BASE_URL or "http://localhost:3000"
  probe_results: list[dict[str, Any]] = []

  try:
    async with session.begin_nested():
      candidates = [
        dict(r)
        for r in (
          await session.execute(
            text("""
              SELECT id, company_id, user_id, bank_name, session_id, status, last_synced_at, last_expiry_notification_at
                FROM bank_connections
               WHERE aggregator = :aggregator AND status IN ('active', 'pending_selection') AND session_id IS NOT NULL
               ORDER BY last_synced_at ASC NULLS FIRST
               LIMIT 100
            """),
            # Enable Banking sessions only: an Open Payments consent id means nothing to it.
            {"aggregator": ENABLE_BANKING_AGGREGATOR},
          )
        )
        .mappings()
        .all()
      ]
  except DBAPIError as e:
    ctx.log.error("failed to fetch connections for health probe", message=str(e.orig))  # noqa: TRY400 - logged as the TS log.error did
    candidates = []

  # A session a recent sync proved alive through ANY of its companies is not probed.
  proven_alive = {c["session_id"] for c in candidates if (ts := _ts(c["last_synced_at"])) is not None and now - ts < PROVEN_ALIVE_S}
  groups: dict[str, list[dict[str, Any]]] = {}
  for connection in candidates:
    if connection["session_id"] in proven_alive:
      continue
    groups.setdefault(connection["session_id"], []).append(connection)

  probed = 0
  for session_id, group in groups.items():
    if time.monotonic() - start > PROBE_BUDGET_S:
      ctx.log.info("probe budget reached", probedSoFar=probed)
      break
    try:
      probed += 1
      health = await api_client.probe_session_health(session_id)
      if health != "dead":
        continue
      group_ids = [str(c["id"]) for c in group]
      try:
        async with session.begin_nested():
          await session.execute(
            text("UPDATE bank_connections SET status = 'expired', error_message = :m WHERE id = ANY(:ids)").bindparams(_IDS),
            {"m": api_client.REAUTH_REQUIRED_MESSAGE, "ids": group_ids},
          )
      except DBAPIError as e:
        ctx.log.error("failed to mark probed-dead connections as expired", error=str(e.orig), connectionIds=group_ids)  # noqa: TRY400
        continue
      # The TS's expiry UPDATE and the notification stamp were committed on their own: commit per group so a later
      # group's failure (or the run's end) cannot undo an expiry whose e-mail has already gone out.
      await session.commit()
      first = group[0]
      await send_consent_expiry_notification(session, first, 0, True, base_url)
      await session.commit()
      ctx.log.info("health probe found a dead session", connectionIds=group_ids, sharedAcrossCompanies=len(group) > 1, bankName=first["bank_name"])
      probe_results.extend({"connectionId": str(c["id"]), "bankName": c["bank_name"]} for c in group)
    except Exception as err:
      ctx.log.error("health probe failed for session", error=str(err), connectionIds=[str(c["id"]) for c in group], bankName=group[0]["bank_name"])  # noqa: TRY400

  summary = {"candidates": len(candidates), "sessions": len(groups), "probed": probed, "probedDead": len(probe_results)}
  ctx.log.info("bank session probe summary", **summary)
  return {**summary, "probeResults": probe_results}


async def _run(name: str, run: Any) -> dict[str, Any]:
  @with_cron_context(name, require_extension="enable-banking")
  async def wrapped(ctx: CronContext) -> dict[str, Any]:
    with db_context(DBContext(actor_type="cron", actor_label=name)):
      async with AsyncSessionMaker() as session:
        result = await run(session, ctx)
        await session.commit()
        return result

  return await wrapped()


async def run_health_probe_cron() -> dict[str, Any]:
  """The `open_banking.health_probe` actor's body: skipped when this installation does not run Enable Banking."""
  return await _run("cron.bank_session_probe", run_health_probe)


@actor(actor_name="open_banking.health_probe", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("30 4 * * *"))
async def open_banking_health_probe() -> None:
  await run_health_probe_cron()


# ── open_banking.continue_initial_backfill: PATCH /accounts' initial backfill past its 60 s race ─────────────────────


async def continue_initial_backfill(
  session: AsyncSession,
  company_id: str,
  user_id: str,
  connection_id: str,
  accounts: list[dict[str, Any]],
  from_date: str,
  to_date: str,
  options: dict[str, Any],
) -> None:
  """The account syncs of a backfill that lost index.ts's Promise.race, run to the end as the TS's syncPromise was
  (enqueued by api.open_banking.extension). Like that orphaned promise it neither sweeps nor persists the sync result,
  so the cron still runs the first sync (initial_sync_completed_at IS NULL), and a failure is swallowed
  (`syncPromise.catch(() => {})`); the imports of the accounts that synced are committed."""
  try:
    await sync_all.sync_all_accounts(
      session, company_id, user_id, connection_id, accounts, from_date, to_date, ExtensionServices().ingest_transactions, options
    )
  except Exception as error:
    _job_log.warning("initial backfill continuation failed: cron will retry", connectionId=connection_id, error=str(error))
  await session.commit()


@actor(actor_name=sync_all.CONTINUE_INITIAL_BACKFILL_ACTOR, priority=TaskPriority.MEDIUM, max_retries=0)
async def open_banking_continue_initial_backfill(
  company_id: str, user_id: str, connection_id: str, accounts: list[dict[str, Any]], from_date: str, to_date: str, options: dict[str, Any]
) -> None:
  context = DBContext(user_id=UUID(user_id), company_id=UUID(company_id), actor_type="user")
  with db_context(context):
    async with AsyncSessionMaker() as session:
      await set_session_context(session, context)
      scope_session(session, UUID(company_id))
      try:
        await continue_initial_backfill(session, company_id, user_id, connection_id, accounts, from_date, to_date, options)
      finally:
        clear_scope(session)


# ── open_banking.sync (0 * * * *): port of src/app/api/extensions/enable-banking/sync/cron/route.ts ──────────────────

MAX_CONNECTIONS_PER_RUN = 300
# Companies synced concurrently; the pool replenishes, so one slow bank holds one worker.
SYNC_CONCURRENCY = 4
# Measured from the start of the run, selection included: no sync is STARTED past the budget; past the report
# deadline the run stops waiting for the syncs still in flight and reports.
TIME_BUDGET_MS = 230_000
REPORT_DEADLINE_MS = 280_000
_DAY_MS = 24 * 60 * 60 * 1000


@dataclass
class BankSyncRunConfig:
  """The run's clock and limits (overridable by the tests, which ran the TS under fake timers)."""

  now_ms: Callable[[], float] = field(default=lambda: time.time() * 1000)
  time_budget_ms: float = TIME_BUDGET_MS
  report_deadline_ms: float = REPORT_DEADLINE_MS
  max_connections: int = MAX_CONNECTIONS_PER_RUN
  concurrency: int = SYNC_CONCURRENCY


type SessionOpener = Callable[[], AbstractAsyncContextManager[AsyncSession]]


def _iso_date(ms: float) -> str:
  return datetime.fromtimestamp(ms / 1000, UTC).date().isoformat()


async def run_bank_sync(
  open_session: SessionOpener, ctx: CronContext, *, config: BankSyncRunConfig | None = None, db_lock: asyncio.Lock | None = None
) -> dict[str, Any]:
  """One hourly run: the DUE connections (cron_plan), each claimed through the shared sync lease before the bank is
  called, synced per company (one company's connections in order, up to SYNC_CONCURRENCY companies at once). Each
  company group works on its own session from `open_session`; `db_lock` serializes the run's own database steps, for a
  caller whose opener hands every group the same session. Returns the run summary with `results`.

  Two ends of Enable Banking are handled here. After the switch campaign's deadline (enable_banking_sunset) the plan puts
  every connection in its `sunset` bucket and the run calls nobody. And should Enable Banking cut us off before that, the
  circuit breaker (provider_circuit) stops the run once the first two connections tried were refused at the credential
  level: no more calls, no error row on any connection, one error line, providerUnavailable in the summary."""
  cfg = config or BankSyncRunConfig()
  start = cfg.now_ms()

  @asynccontextmanager
  async def db_step() -> Any:
    async with db_lock or contextlib.nullcontext():
      yield

  async with open_session() as session:
    async with db_step():
      # Clean up stale pending connections (older than 1 hour). Enable Banking rows only, as every query here: an Open
      # Payments connection is never touched or sent to Enable Banking.
      async with session.begin_nested():
        stale = (
          await session.execute(
            text("""DELETE FROM bank_connections WHERE aggregator = :aggregator AND status = 'pending'
                     AND created_at < CAST(CAST(:t AS text) AS timestamptz) RETURNING id"""),
            {"aggregator": ENABLE_BANKING_AGGREGATOR, "t": sync_lease.iso_ms(cfg.now_ms() - 60 * 60 * 1000)},
          )
        ).all()
      if stale:
        ctx.log.info("cleaned up stale pending connections", count=len(stale))
      try:
        candidates = [
          pg_row(r)
          for r in (
            await session.execute(
              text("SELECT * FROM bank_connections WHERE aggregator = :aggregator AND status = 'active' ORDER BY last_synced_at ASC NULLS FIRST, id ASC"),
              {"aggregator": ENABLE_BANKING_AGGREGATOR},
            )
          )
          .mappings()
          .all()
        ]
        entitled = await capabilities.get_company_ids_with_capability(session, [c["company_id"] for c in candidates], CAPABILITY.bank_sync)
      except Exception as error:
        ctx.log.error("failed to build entitled bank sync work list", error=str(error))  # noqa: TRY400 - the TS ctx.log.error
        raise
      await session.commit()

  # The batch limit applies only after entitlement filtering (inside the plan).
  # Once the switch campaign's deadline has passed the feed is over: the plan sets every connection aside.
  plan = cron_plan.plan_bank_sync_run(candidates, entitled, start, cfg.max_connections, sunset=enable_banking_sunset())
  connections: list[dict[str, Any]] = plan["selected"]
  ctx.log.info("bank sync work list built", **plan["stats"])
  base_url = settings.FRONTEND_BASE_URL or "http://localhost:3000"

  results: list[dict[str, Any]] = []
  # One PSD2 session can back several companies: one warning mail per (user, session).
  notified_sessions: set[str] = set()
  lease_lost = 0
  # Enable Banking refusing the application (not a consent): after the first two connections tried answer that way the run
  # starts no further one.
  circuit = ProviderCircuit()
  sync_log = create_logger("cron.bank_sync", {"requestId": ctx.request_id})

  def notify_key(c: dict[str, Any]) -> str:
    return f"{c['user_id']}:{c.get('session_id') or 'none'}"

  async def sync_connection(session: AsyncSession, connection: dict[str, Any]) -> None:
    nonlocal lease_lost
    sync_started_at = sync_lease.iso_ms(cfg.now_ms())
    try:
      async with db_step():
        claimed = await sync_lease.claim_sync_lease(session, connection["id"], cfg.now_ms())
        await session.commit()
      if not claimed:
        lease_lost += 1
        return

      now = cfg.now_ms()
      days_left = api_client.get_days_until_expiry(connection.get("consent_expires"), now)
      if days_left is not None and days_left <= 0:
        async with db_step():
          await bank_sync.persist_bank_sync_failure(
            session,
            {
              "companyId": connection["company_id"],
              "connectionId": connection["id"],
              "sessionId": connection.get("session_id"),
              "startedAt": sync_started_at,
              "status": "expired",
              "message": api_client.REAUTH_REQUIRED_MESSAGE,
            },
          )
          if notify_key(connection) not in notified_sessions:
            notified_sessions.add(notify_key(connection))
            await send_consent_expiry_notification(session, connection, 0, True, base_url)
          await session.commit()
        results.append(
          {
            "connectionId": connection["id"],
            "userId": connection["user_id"],
            "bankName": connection["bank_name"],
            "imported": 0,
            "duplicates": 0,
            "errors": 0,
            "status": "expired",
            "daysUntilExpiry": 0,
          }
        )
        return

      expiring_soon = api_client.is_consent_expiring_soon(connection.get("consent_expires"), now)
      if expiring_soon and days_left is not None and (days_left <= 3 or days_left == 7) and notify_key(connection) not in notified_sessions:
        notified_sessions.add(notify_key(connection))
        async with db_step():
          await send_consent_expiry_notification(session, connection, days_left, False, base_url)
          await session.commit()

      to_date = _iso_date(cfg.now_ms())
      # First sync: the date saved with the account selection, else the 90-day PSD2 maximum. Later: the 7-day window, widened
      # over any gap since the last sync.
      is_first_sync = not connection.get("initial_sync_completed_at")
      lookback_days = cron_plan.cron_lookback_days(connection, cfg.now_ms())
      if is_first_sync:
        ctx.log.info(
          "first sync for connection",
          connectionId=connection["id"],
          requestedFrom=connection.get("initial_sync_requested_from"),
          lookbackDays=lookback_days,
        )
      elif lookback_days > cron_plan.INCREMENTAL_LOOKBACK_DAYS:
        ctx.log.info(
          "gap since last sync: widening lookback", connectionId=connection["id"], lastSyncedAt=connection.get("last_synced_at"), lookbackDays=lookback_days
        )
      from_date = _iso_date(cfg.now_ms() - lookback_days * _DAY_MS)

      # Keep the full list for the write-back; sync only the synced subset (switched on, never a mirror card account).
      all_accounts = [dict(a) for a in (connection.get("accounts_data") or [])]
      accounts = [a for a in all_accounts if is_synced_account(a)]

      async with db_step():
        outcome = await run_connection_sync(
          session,
          company_id=connection["company_id"],
          user_id=connection["user_id"],
          connection=connection,
          accounts=accounts,
          from_date=from_date,
          to_date=to_date,
          lookback_days=lookback_days,
          first_sync=is_first_sync,
          started_at=sync_started_at,
          log=sync_log,
        )
        await session.commit()
      results.append(
        {
          "connectionId": connection["id"],
          "userId": connection["user_id"],
          "bankName": connection["bank_name"],
          "imported": outcome.imported,
          "duplicates": outcome.duplicates,
          "errors": outcome.errors,
          "status": "expiring_soon" if expiring_soon else "synced",
          "daysUntilExpiry": days_left,
        }
      )
      circuit.record(None)
    except asyncio.CancelledError:
      raise
    except Exception as error:
      circuit.record(error)
      await _record_failure(session, connection, error, sync_started_at)

  async def _record_failure(session: AsyncSession, connection: dict[str, Any], error: Exception, sync_started_at: str) -> None:
    # A dead PSD2 session is a re-auth condition: 'expired'. A bank refusing right now, the connector hop failing, a call
    # nobody answered in time, a result made obsolete or a routing conflict say nothing about the session: retryable, the
    # row is left alone. So is a refusal of OUR credentials (a 401/403 naming no session): it is about the application.
    is_session_dead = isinstance(error, api_client.SessionExpiredError)
    is_transient = (
      isinstance(error, api_client.AspspUnavailableError | api_client.ConnectorSyncError | bank_sync.BankSyncResultObsoleteError)
      or is_timeout_error(error)
      or bank_sync.is_bank_routing_conflict(error)
      or is_credential_rejection_error(error)
    )
    failure_status = "expired" if is_session_dead else "error"
    async with db_step():
      cooldown_ms = await sync_lease.apply_rate_limit_cooldown(session, connection, error, cfg.now_ms())
      failure_message = api_client.REAUTH_REQUIRED_MESSAGE if is_session_dead else api_client.SYNC_FAILED_MESSAGE

      async def emit(ev: Any) -> None:
        await event_bus.emit(ev, session=session)

      await sync_failure_event.emit_bank_sync_failed(
        emit,
        {
          "connectionId": connection["id"],
          "companyId": connection["company_id"],
          "userId": connection["user_id"],
          "bankName": connection["bank_name"],
          "status": connection["status"] if is_transient else failure_status,
          "trigger": "cron",
          "error": error,
        },
      )
      failure_context = {
        "connectionId": connection["id"],
        "userId": connection["user_id"],
        "bankName": connection["bank_name"],
        "consentExpires": connection.get("consent_expires"),
        "lastSyncedAt": connection.get("last_synced_at"),
      }
      if is_session_dead:
        ctx.log.warning("bank session expired for connection", **failure_context, reason=str(error))
      elif is_credential_rejection_error(error):
        # Never the body: a provider refusal can quote request details.
        ctx.log.warning("enable banking refused the application credentials, connection left untouched", **failure_context, status=error.status)
      elif is_transient:
        extra: dict[str, Any] = {}
        if cooldown_ms is not None:
          extra["rateLimitCooldownMinutes"] = math.floor(cooldown_ms / 60_000 + 0.5)
        if isinstance(error, api_client.ConnectorSyncError):
          extra.update(connectorCode=error.code, connectorStatus=error.status, issues=error.issues)
        else:
          extra["aspspReason"] = error.reason if isinstance(error, api_client.AspspUnavailableError) else None
        ctx.log.warning("transient bank sync failure, connection left untouched", **failure_context, **extra, reason=str(error))
      else:
        ctx.log.error("sync failed for connection", error=str(error), **failure_context)

      # The one transient failure a retry never fixes: store the picker advice, status stays 'active'. Best effort.
      if bank_sync.is_bank_route_unresolved(error):
        try:
          await bank_sync.persist_bank_route_needs_configuration(session, {"companyId": connection["company_id"], "connectionId": connection["id"]})
        except Exception as persist_error:
          ctx.log.error("could not store the account selection advice", error=str(persist_error), **failure_context)  # noqa: TRY400
      if not is_transient:
        await bank_sync.persist_bank_sync_failure(
          session,
          {
            "companyId": connection["company_id"],
            "connectionId": connection["id"],
            "sessionId": connection.get("session_id"),
            "startedAt": sync_started_at,
            "status": failure_status,
            "message": failure_message,
          },
        )
      await session.commit()
    results.append(
      {
        "connectionId": connection["id"],
        "userId": connection["user_id"],
        "bankName": connection["bank_name"],
        "imported": 0,
        "duplicates": 0,
        "errors": 1,
        "status": "rate_limited" if cooldown_ms is not None else failure_status,
      }
    )

  # Concurrency is per COMPANY: the post-sync sweep is company-scoped, so one company's connections run in order.
  company_groups: dict[str, list[dict[str, Any]]] = {}
  for connection in connections:
    company_groups.setdefault(connection["company_id"], []).append(connection)
  groups = list(company_groups.values())

  def budget_spent() -> bool:
    return cfg.now_ms() - start > cfg.time_budget_ms

  async def sync_company_group(group: list[dict[str, Any]], _index: int) -> None:
    async with open_session() as session:
      for connection in group:
        # Before every connection, not every company. A tripped circuit stops the run the same way.
        if budget_spent() or circuit.tripped:
          return
        await sync_connection(session, connection)

  pool = asyncio.ensure_future(map_with_concurrency(groups, cfg.concurrency, sync_company_group)) if groups else None
  hit_deadline = False
  if pool is not None:
    remaining_s = max(0.0, cfg.report_deadline_ms - (cfg.now_ms() - start)) / 1000
    done, _ = await asyncio.wait({pool}, timeout=remaining_s)
    if pool in done:
      pool.result()
    else:
      # The TS answered at the deadline and the platform killed the rest at maxDuration; here the syncs still in
      # flight are cancelled before the actor returns (their sessions close with it). They stay due.
      hit_deadline = True
      pool.cancel()
      with contextlib.suppress(asyncio.CancelledError):
        await pool

  total_imported = sum(r["imported"] for r in results)
  total_expired = sum(1 for r in results if r["status"] == "expired")
  total_expiring_soon = sum(1 for r in results if r["status"] == "expiring_soon")
  total_failed = sum(1 for r in results if r["status"] == "error")
  total_rate_limited = sum(1 for r in results if r["status"] == "rate_limited")
  # Selected but never finished: due again next run. With the circuit tripped the unstarted ones were skipped on purpose and
  # are reported as such, not as a budget problem.
  not_finished = len(connections) - len(results) - lease_lost
  skipped_by_circuit = not_finished if circuit.tripped else 0
  deferred_by_time_budget = 0 if circuit.tripped else not_finished
  summary = {
    **plan["stats"],
    "processed": len(results),
    "completed": len(results) - total_failed - total_rate_limited,
    "totalImported": total_imported,
    "totalExpired": total_expired,
    "totalExpiringSoon": total_expiring_soon,
    "totalFailed": total_failed,
    "totalRateLimited": total_rate_limited,
    "leaseLost": lease_lost,
    "deferredByTimeBudget": deferred_by_time_budget,
    "hitReportDeadline": hit_deadline,
    "providerUnavailable": circuit.tripped,
    "credentialFailures": circuit.credential_failures,
    "skippedByCircuit": skipped_by_circuit,
  }
  if circuit.tripped:
    # The one line for the whole run. Every connection stays 'active' and stops syncing, so this is an error.
    ctx.log.error(
      "enable banking refused the application credentials on the first connections tried; run stopped",
      credentialFailures=circuit.credential_failures,
      skippedByCircuit=skipped_by_circuit,
    )
  elif deferred_by_time_budget > 0 or plan["stats"]["deferredByBatchLimit"] > 0:
    ctx.log.warning("bank sync run did not reach every due connection", **summary)
  ctx.log.info("bank sync summary", **summary)
  return {**summary, "results": results}


async def run_bank_sync_cron() -> dict[str, Any]:
  """The `open_banking.sync` actor's body (cron.bank_sync context, AsyncSessionMaker per group). Not scheduled yet:
  the actor stays api.worker.cron_placeholders' placeholder while mcp's get_authorization_header and bank_connector_mode
  are PortStubs, which every Enable Banking call of a sync goes through (a run now would park every connection in
  'error'). mcp registers
  `@actor(actor_name="open_banking.sync", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("0 * * * *"))` on
  this when it lands them, and removes the placeholder row."""

  @with_cron_context("cron.bank_sync")
  async def wrapped(ctx: CronContext) -> dict[str, Any]:
    with db_context(DBContext(actor_type="cron", actor_label="cron.bank_sync")):
      return await run_bank_sync(AsyncSessionMaker, ctx)

  return await wrapped()
