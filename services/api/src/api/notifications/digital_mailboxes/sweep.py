"""The cron's pass over every connected mailbox (port of src/lib/digital-mailboxes/sweep.ts): a pending Kivra connection is looked up
(the activation webhook may never have reached us), and every active one is read. The webhooks make arrival prompt; this sweep makes it
certain. Bounded by a time budget so one slow provider never runs the job past its limit: what is left waits for the next run.

An active Kivra mailbox the webhook is proven to carry is read about once a day instead of every run: Kivra retries an undelivered
webhook for about a week, so a daily read is the safety net they advise (crm#1524).

A connection that fails is retried on every run, which heals a provider's bad hour and nothing else. One failing for more than a day is
reported to the team, once per failure. When the failure began is kept in provider_meta (connections.failure_bookkeeping): last_error_at
is the latest failed contact, and the Inkorg shows it as that.

Each connection's writes are committed before the next one is read, as Accounted's autocommitted writes were: a run cut short keeps what
it filed, and no row stays locked while another provider answers."""

import time
from collections.abc import Callable
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.dates import js_date_parse
from api.common.js_error import error_message, js_slice
from api.notifications.digital_mailboxes import connect, connections, providers, receive
from api.notifications.digital_mailboxes.connections import Connection
from api.notifications.digital_mailboxes.logs import CallerLog, log_error, log_warning
from api.transactions.payments.order_release import keep_written

# How long a Kivra mailbox the webhook carries rests between reads: a day, less half a sweep interval, so the read keeps its ten-minute
# slot instead of drifting one slot later every day.
KIVRA_SAFETY_NET_MS = (24 * 60 - 5) * 60 * 1000


def kivra_daily_read_due(connection: Connection, now_ms: float) -> bool:
  """Whether the connection's daily safety-net read is due (never read counts as due)."""
  last = js_date_parse(connection["last_synced_at"] or "")
  return last is None or now_ms - last >= KIVRA_SAFETY_NET_MS


async def kivra_webhook_carries(session: AsyncSession, connection: Connection) -> bool:
  """Whether Kivra's webhook carries this connection: it is active and the newest document the company has from Kivra was filed by the
  webhook. Proven by delivery, not assumed from configuration. A document the webhook missed is filed by a sweep or a person, which puts
  the connection back on every run until the webhook delivers again; so does a mailbox the webhook has not delivered to yet. A failed
  lookup reads as not carried: when in doubt, read."""
  if connection["receive_state"] != "active":
    return False
  sql = text("SELECT fetched_by ->> 'type' FROM arrivals WHERE company_id = :c AND source = 'kivra' ORDER BY created_at DESC LIMIT 1")
  try:
    async with session.begin_nested():
      return await session.scalar(sql, {"c": UUID(connection["company_id"])}) == "webhook"
  except Exception:
    return False


async def _keep(session: AsyncSession) -> None:
  """Commit what the last step wrote. A transaction a failed statement broke is dropped instead, so the next connection can be read."""
  try:
    await keep_written(session)
  except Exception:
    await session.rollback()


async def _record_failures(session: AsyncSession, rows: list[Connection], now_ms: Callable[[], float], log: CallerLog) -> int:
  """Record where each connection's failure stands, and report those failing for more than a day: how many were reported."""
  stuck: list[dict[str, Any]] = []
  for row in rows:
    bookkeeping = connections.failure_bookkeeping(row, now_ms())
    if not bookkeeping:
      continue
    company_id, provider = row["company_id"], row["provider"]
    try:
      async with session.begin_nested():
        written = await connections.write_provider_meta_if_unchanged(session, row, bookkeeping["providerMeta"])
    except Exception as err:
      # Nothing recorded, so nothing reported: the next run tries again.
      log_warning(log, "digital mailbox failure state could not be recorded", companyId=company_id, provider=provider, reason=error_message(err))
      continue
    if written and bookkeeping["report"]:
      since, reason = bookkeeping["providerMeta"]["failing_since"], js_slice(row["last_error"] or "", 200)
      stuck.append({"companyId": company_id, "provider": provider, "failingSince": since, "reason": reason})
  await _keep(session)
  if stuck:
    log_error(log, "digital mailbox connections have failed for more than a day", count=len(stuck), connections=stuck[:20])
  return len(stuck)


async def sweep_digital_mailboxes(
  session: AsyncSession, *, log: CallerLog, budget_ms: float = 240_000, now_ms: Callable[[], float] = lambda: time.time() * 1000
) -> dict[str, Any]:
  """One run: `{connections, activated, filed, failed, deferred, resting, stuck, errors: [{companyId, provider, reason}], skipped?}`.
  `deferred` are the connections not reached in this run's budget, `resting` the Kivra connections the webhook carries that are not due
  for their daily read, `stuck` those reported in this run for having failed for more than a day; `skipped` is 'not_configured' or
  'inbox_unavailable'."""
  deadline = now_ms() + budget_ms
  configured = providers.get_digital_mailbox_providers()
  summary: dict[str, Any] = {"connections": 0, "activated": 0, "filed": 0, "failed": 0, "deferred": 0, "resting": 0, "stuck": 0, "errors": []}
  if not any(provider["receiver"] for provider in configured.values()):
    return {**summary, "skipped": "not_configured"}

  rows = await connections.list_receiving_connections(session)
  summary["connections"] = len(rows)
  # Before any row is written in this run: each write is guarded on the row as it was just read, and at most one is made per row and
  # failure stage (started, reported, healed), not one per run.
  summary["stuck"] = await _record_failures(session, rows, now_ms, log)

  for index, row in enumerate(rows):
    if now_ms() > deadline:
      summary["deferred"] = len(rows) - index
      break
    provider = configured.get(row["provider"])
    if not provider or not provider["receiver"]:
      continue
    try:
      await _sweep_connection(session, row, provider, summary, now_ms, log)
    except receive.InboxUnavailableError:
      return {**summary, "skipped": "inbox_unavailable"}
    except Exception as err:
      summary["errors"].append({"companyId": row["company_id"], "provider": row["provider"], "reason": error_message(err)})
    await _keep(session)
  return summary


async def _sweep_connection(
  session: AsyncSession, connection: Connection, provider: dict[str, Any], summary: dict[str, Any], now_ms: Callable[[], float], log: CallerLog
) -> None:
  is_kivra = connection["provider"] == "kivra"
  if is_kivra and provider["config"]["webhookSecret"] and not kivra_daily_read_due(connection, now_ms()) and await kivra_webhook_carries(session, connection):
    summary["resting"] += 1
    return
  if is_kivra and connection["receive_state"] == "pending":
    identity = await connect.load_company_identity(session, connection["company_id"])
    if not identity or not identity["orgNumber"]:
      return
    # Held back (the company may not read the inbox) or not listed by Kivra yet: waits for the next run.
    activation = await connect.activate_pending_kivra(session, provider, connection, identity["orgNumber"], log)
    if not activation["ok"] or not activation["data"]:
      return
    connection = activation["data"]
    summary["activated"] += 1
  result = await receive.sync_connection(
    session, connection=connection, receiver=provider["receiver"], actor={"type": "cron", "label": "Kivra" if is_kivra else "Billo"}, log=log
  )
  summary["filed"] += result["filed"]
  summary["failed"] += result["failed"]
