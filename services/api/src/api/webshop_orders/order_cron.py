"""The nightly sync shared by the webshop order crons (Shopify, WooCommerce, Zettle) and the Stripe balance feed (port of
src/lib/webshop-orders/order-cron.ts). Each actor says which extension, table, cursor, capability and sync function it
runs; what a run is lives here once:

  - a disabled extension is skipped by the cron context (require_extension) before this runner is reached;
  - candidates are the active, opted-in connections, oldest cursor first, snapshotted page by page before any sync
    moves a cursor;
  - a connection whose company is not entitled is skipped without touching its cursor;
  - connections are synced in that order until the 240 s budget runs out, shared with each sync, which stops between
    pages and keeps its cursor for the next run. A connection the budget does not reach keeps its older cursor, so the
    next night it goes ahead of the ones synced tonight. No count cap (crm#2164);
  - rows a sync could not write (OrderSyncSummary.errors) are logged as an error per connection;
  - a sync that throws is written on its connection (error_message, which the settings panel shows also on a connected
    row) and cleared by the next sync that runs through;
  - an installation that runs the extension without its credentials (is_configured false) processes nothing and says
    why: an error when connections with sync on are left unsynced by it, an info line when there are none.

Read-only against the stores, and it never posts to the journal: rows land unbooked. Emits no events. Core cannot import
an extension, so the extension's own functions arrive through the spec.

Fortknox: every PostgREST call was its own transaction, so what a sync wrote before it threw stayed. The run commits
after each connection instead, on failure too; a sync keeps its own refused statements in savepoints.
"""

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from sqlalchemy import text
from sqlalchemy.exc import PendingRollbackError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.cron_context import CronContext
from api.common.error_messages import user_facing_failure
from api.common.js_error import database_error_fields, js_slice
from api.companies import capabilities
from api.logging import Logger

CANDIDATE_PAGE_SIZE = 100
"""Page size when scanning candidates ordered by their order cursor."""
MAX_CANDIDATES_SCANNED = 2000
"""Hard stop so a flood of non-entitled rows cannot burn the budget scanning."""
TIME_BUDGET_MS = 240_000

# The longest failure text stored on a connection.
_FAILURE_NOTE_MAX = 400


@dataclass(slots=True)
class OrderSyncSummary:
  inserted: int = 0
  updated: int = 0
  errors: int = 0
  """Rows the sync could not write (or skipped as unreadable); its own warnings say which."""
  deadline_reached: bool = False
  revoked: bool = False
  locked: bool = False
  """A manual sync holds the claim; it advances the cursor itself."""


SyncFunction = Callable[[AsyncSession, dict[str, Any], Logger, int], Awaitable[OrderSyncSummary]]


@dataclass(frozen=True, slots=True)
class WebshopOrderCronSpec:
  extension_id: str
  """Registry id, e.g. 'shopify', for logs."""
  label: str
  """Name in logs and answers, e.g. 'Shopify'."""
  table: str
  """Connection table, e.g. 'shopify_connections'."""
  capability: str
  is_configured: Callable[[], bool]
  sync: SyncFunction
  """(session, connection row, log, deadline in epoch ms)."""
  cursor_column: str = "last_order_synced_at"
  """The sync cursor the candidates are ordered by, oldest first. Each sync moves it forward (its scanned-through
  watermark included), which is what rotates a connection to the back."""
  before_sync: Callable[[AsyncSession, Logger], Awaitable[None]] | None = None
  """Housekeeping before the candidates are read; its failure is the spec's to log."""


class ConnectionResult(TypedDict):
  connectionId: str
  inserted: int
  updated: int
  status: Literal["synced", "revoked", "locked", "error"]


def _now_ms() -> int:
  return int(time.time() * 1000)


def _message(error: BaseException) -> str:
  fields = database_error_fields(error)
  return fields["message"] if fields else str(error)


def failure_note(label: str, error: BaseException) -> str:
  """The text a failed nightly sync leaves on its connection: our lead sentence, then the error as user_facing_failure
  reads it."""
  detail = user_facing_failure(error, "Vi försöker igen nästa natt.")
  return js_slice(f"Den senaste automatiska hämtningen från {label} misslyckades. {detail}", _FAILURE_NOTE_MAX)


async def _write_failure_note(session: AsyncSession, ctx: CronContext, table: str, connection: dict[str, Any], note: str | None) -> None:
  """Writes (or with None, clears) the failure text on an active connection. Only active: a sync that found the
  credentials revoked has flipped the status and written its own text, which this must not replace. A failed write is
  logged and nothing more: the note is a courtesy to the user and must not turn a synced connection into a failed run."""
  # Nothing stored, nothing to clear. A failure is always written: the row read at the start of the run may still carry
  # a text that the sync cleared on an early page before it threw on a later one.
  if note is None and not connection.get("error_message"):
    return
  try:
    async with session.begin_nested():
      await session.execute(
        text(f"UPDATE {table} SET error_message = CAST(:note AS text) WHERE id = CAST(:id AS uuid) AND status = 'active'"),
        {"note": note, "id": connection["id"]},
      )
  except Exception as err:
    ctx.log.warning("could not write the sync failure text on the connection", connectionId=connection["id"], error=_message(err))


async def _report_not_configured(session: AsyncSession, ctx: CronContext, spec: WebshopOrderCronSpec) -> None:
  """The run cannot sync because this installation lacks the extension's credentials. Whether that loses anything
  depends on the connections that expect a sync: count them, and report an error when there are any."""
  try:
    async with session.begin_nested():
      count = await session.scalar(text(f"SELECT count(*) FROM {spec.table} WHERE status = 'active' AND transaction_sync_enabled"))
  except Exception as err:
    ctx.log.error(  # noqa: TRY400 - the TS log.error
      f"{spec.label} is not configured, and its connections could not be counted", error=_message(err), extensionId=spec.extension_id, alert=True
    )
    return
  if count:
    ctx.log.error(f"{spec.label} is not configured; connections with sync on are not synced", extensionId=spec.extension_id, alert=True, connections=count)
  else:
    ctx.log.info(f"{spec.label} is not configured and no connection has sync on; nothing to sync", extensionId=spec.extension_id)


async def _end_transaction(session: AsyncSession) -> None:
  """Keep what the sync wrote, as Accounted's separate writes were kept; a transaction the database already gave up on
  ends here as a rollback, so the next connection starts clean."""
  try:
    await session.commit()
  except PendingRollbackError:
    await session.rollback()


async def _fetch_page(session: AsyncSession, spec: WebshopOrderCronSpec, offset: int) -> list[dict[str, Any]]:
  rows = await session.execute(
    text(f"""
      SELECT * FROM {spec.table} WHERE status = 'active' AND transaction_sync_enabled
      ORDER BY {spec.cursor_column} ASC NULLS FIRST LIMIT :limit OFFSET :offset
    """),
    {"limit": CANDIDATE_PAGE_SIZE, "offset": offset},
  )
  return [pg_row(r) for r in rows.mappings()]


async def run_webshop_order_cron(session: AsyncSession, ctx: CronContext, spec: WebshopOrderCronSpec, now: Callable[[], int] = _now_ms) -> dict[str, Any]:
  """One nightly run: its JSON summary. A failed candidate read raises, which the ledger records as a failed run."""
  # The budget covers the whole run, housekeeping included: the deadline is fixed before any await.
  deadline_ms = now() + TIME_BUDGET_MS

  if not spec.is_configured():
    await _report_not_configured(session, ctx, spec)
    return {"message": f"{spec.label} not configured", "processed": 0}

  if spec.before_sync is not None:
    await spec.before_sync(session, ctx.log)
    await session.commit()

  # Snapshot the candidate list BEFORE syncing any of it. Each sync moves its row's cursor to "now" (to the tail of this
  # ordering), so paging with a live offset would re-fetch already-synced rows on page 2 and never reach the eligible
  # rows that slid into the gap.
  candidates: list[dict[str, Any]] = []
  for offset in range(0, MAX_CANDIDATES_SCANNED, CANDIDATE_PAGE_SIZE):
    try:
      page = await _fetch_page(session, spec, offset)
    except Exception as error:
      fields = database_error_fields(error) or {}
      ctx.log.error(f"failed to fetch {spec.extension_id} connections", message=_message(error), code=fields.get("code"))  # noqa: TRY400 - the TS log.error
      raise
    candidates.extend(page)
    if len(page) < CANDIDATE_PAGE_SIZE:
      break

  if not candidates:
    return {"message": "No connections with transaction sync enabled", "processed": 0}

  results: list[ConnectionResult] = []
  scanned = 0
  row_errors = 0
  for connection in candidates:
    if now() >= deadline_ms:
      ctx.log.info("time budget reached", processedSoFar=len(results), scanned=scanned)
      break
    scanned += 1
    ids = {"connectionId": connection["id"], "companyId": connection["company_id"]}

    if not await capabilities.has_capability(session, connection["company_id"], spec.capability):
      ctx.log.info("skip: capability not entitled", companyId=connection["company_id"])
      continue

    try:
      summary = await spec.sync(session, connection, ctx.log, deadline_ms)
      if summary.locked:
        results.append({"connectionId": connection["id"], "inserted": 0, "updated": 0, "status": "locked"})
        await _end_transaction(session)
        continue
      if summary.deadline_reached:
        ctx.log.info("connection stopped early on time budget; remaining rows resume next run", connectionId=connection["id"])
      if summary.errors:
        row_errors += summary.errors
        ctx.log.error(f"{spec.extension_id} sync left rows unwritten", **ids, errors=summary.errors)
      # The sync ran through, so an earlier night's failure is over. The order syncs clear the text themselves when their
      # cursor moves; this covers the Stripe feed and a run whose cursor had nothing to move to. Not a sync the budget
      # stopped: it may not have reached the provider.
      if not summary.revoked and not summary.deadline_reached:
        await _write_failure_note(session, ctx, spec.table, connection, None)
      results.append(
        {
          "connectionId": connection["id"],
          "inserted": summary.inserted,
          "updated": summary.updated,
          "status": "revoked" if summary.revoked else "synced",
        }
      )
    except Exception as error:
      ctx.log.error(f"{spec.extension_id} order sync failed for connection", error=_message(error), **ids)  # noqa: TRY400 - the TS log.error
      await _end_transaction(session)
      await _write_failure_note(session, ctx, spec.table, connection, failure_note(spec.label, error))
      results.append({"connectionId": connection["id"], "inserted": 0, "updated": 0, "status": "error"})
    await _end_transaction(session)

  total_inserted = sum(r["inserted"] for r in results)
  ctx.log.info(
    f"{spec.extension_id} order sync summary",
    processed=len(results),
    scanned=scanned,
    totalInserted=total_inserted,
    failed=sum(1 for r in results if r["status"] == "error"),
    rowErrors=row_errors,
  )
  return {"processed": len(results), "inserted": total_inserted, "results": results}
