"""The manual routes every cursor-based connector feed (Shopify, WooCommerce, Zettle, Stripe) serves under
/extensions/ext/<id>/: status, "Synka nu", the backfill, the nightly-sync toggle and disconnect (port of
src/lib/feed-sync/connector-routes.ts).

The factory is the one implementation; a connector supplies its table, cursor and sync function, and keeps only what is
genuinely its own (connect, callbacks, a richer status). Core code: the integrations import this, never the other way
round.

Accounted read a connection's secrets on the service role and wrote on the session client, whose RLS gated the writes.
Here both are the request session: the dispatcher has checked the company and refused viewers, and every statement filters
by company_id. Each Supabase call committed on its own, so the writes the TS committed before going on (the backfill's
cursor, one connection's finished sync, the local revoke) commit at that point.
"""

import time
from collections.abc import Awaitable, Callable, Hashable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import Select, Table, Text, Uuid, cast, literal, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.auth.rate_limit_http import check_rate_limit
from api.bookkeeping.ledger_coverage import ledger_covered_through
from api.bookkeeping.rows import pg_error_message, pg_row
from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.error_messages import user_facing_failure
from api.common.js_json import json_parse
from api.companies.capabilities import require_capability
from api.events.types import EventPayload, event
from api.integrations.types import ApiRouteDefinition, ExtensionContext, ExtensionLogger
from api.models.base import Model
from api.transactions.bank_sync_failure import recover_transaction
from api.transactions.feed_sync import BackfillDateError, backfill_date_error_message, parse_backfill_from

RATE_LIMIT_SYNC = {"max_requests": 10, "window_ms": 60_000}
RATE_LIMIT_BACKFILL = {"max_requests": 5, "window_ms": 60_000}
"""Per user and connector; the MCP door shares the panel's budget."""
RATE_LIMIT_DISCONNECT = {"max_requests": 10, "window_ms": 60_000}

MANUAL_SYNC_BUDGET_MS = 240_000
"""Wall clock a single manual run may spend before it stops, reports a partial sync and resumes where it stopped on the
next press."""

_LOCKED_MESSAGE = "En synkronisering pågår redan. Försök igen om en stund."
_SYNC_FAILED_MESSAGE = "Synkroniseringen misslyckades. Försök igen."

type FeedConnection = dict[str, Any]
"""A connections row as PostgREST answered it (api.bookkeeping.rows.pg_row): ids and timestamps are strings."""

type FeedSyncSummary = Mapping[str, Any]
"""What every connector's sync answers, in its wire keys: `deadlineReached`, `locked` (another run held the connection's
sync lock: nothing ran), `revoked`; extra counts pass through to the panel."""


@dataclass(frozen=True, slots=True, kw_only=True)
class FeedDisconnectSpec:
  columns: tuple[str, ...]
  """Columns the lookup reads besides id and status."""
  clear_columns: tuple[str, ...]
  """Credential and handshake columns cleared on revoke."""
  event_type: type[EventPayload]
  """The `<id>.disconnected` event."""
  event_identity: Callable[[FeedConnection], dict[str, str | None]]
  """The provider identity the event carries, by payload field (shop_domain, store_url, ...)."""
  revoke_remote: Callable[[FeedConnection, ExtensionLogger], Awaitable[None]] | None = None
  """Best-effort revoke at the provider; a raise is logged and the local revoke goes on."""


@dataclass(frozen=True, slots=True, kw_only=True)
class FeedConnectorSpec:
  extension_id: Literal["shopify", "woocommerce", "zettle", "stripe"]
  """The extension id: rate-limit prefixes and log lines."""
  model: type[Model]
  """The connections table, one row per connect attempt."""
  capability: str
  """The paid capability every feed route checks."""
  cursor_column: str
  """The sync cursor: the backfill moves it back to the chosen date."""
  max_backfill_years: int
  settlement_accounts: tuple[str, ...]
  """The ledger account(s) the connector's money settles on (1686 for every feed today). A hand-entered voucher on one of
  them says the books already hold that day, and a backfill starts after it (crm#1386)."""
  not_connected_message: str
  """404 copy when the company has no active connection (Swedish)."""
  status_columns: tuple[str, ...]
  """Columns safe to hand to the browser: never the encrypted credentials."""
  is_configured: Callable[[], bool]
  sync: Callable[[AsyncSession, FeedConnection, float | None], Awaitable[FeedSyncSummary]]
  """One run: (session, connection, deadline in epoch ms)."""
  disconnect: FeedDisconnectSpec
  backfill_cursor: Callable[[str], str] | None = None
  """The cursor (ISO) a validated backfill start day ('YYYY-MM-DD') becomes. Default: midnight UTC. A connector that dates
  its rows on the Swedish calendar day starts the chosen day at Swedish midnight instead, or the first hour or two of that
  day would fall outside its own backfill."""
  store_column: str | None = None
  """The column naming the store a connection reaches, for a connector that may hold several (WooCommerce). None: one
  connection per company."""
  manual_sync_budget_ms: int | None = MANUAL_SYNC_BUDGET_MS
  """The manual run's time budget. None runs unbounded, which no connector does."""

  @property
  def table(self) -> Table:
    table = self.model.__table__
    assert isinstance(table, Table)
    return table


# ── Shared helpers ───────────────────────────────────────────────────────────────────────────────────────────────────


def _now_ms() -> float:
  return time.time() * 1000


def _budget_deadline(spec: FeedConnectorSpec) -> float | None:
  return None if spec.manual_sync_budget_ms is None else _now_ms() + spec.manual_sync_budget_ms


def _message(error: Exception) -> str:
  return pg_error_message(error) if isinstance(error, DBAPIError) else str(error)


def _company_ctx(ctx: ExtensionContext | None) -> ExtensionContext:
  if ctx is None:
    raise RuntimeError("Feed connector routes run with a company context")
  return ctx


async def _body(request: Request) -> Mapping[str, Any]:
  """`await request.json().catch(() => ({}))`: a body of JSON `null` still raised on the first property read."""
  try:
    parsed = json_parse(await request.body())
  except ValueError:
    return {}
  if parsed is None:
    raise TypeError("Cannot read properties of null")
  return parsed if isinstance(parsed, dict) else {}


def _uuid(value: str) -> Any:
  """The id as sent, cast by Postgres: one that is no uuid is a failed read, not a crash."""
  return cast(literal(value, Text), Uuid)


async def _read(session: AsyncSession, statement: Select[Any]) -> list[FeedConnection]:
  """The rows, or none on a database error (the TS read `data` only)."""
  try:
    async with session.begin_nested():
      return [pg_row(row) for row in (await session.execute(statement)).mappings()]
  except DBAPIError:
    return []


async def _feature_gate(ctx: ExtensionContext, capability: str, prefix: str, limit: Mapping[str, int]) -> Response | None:
  capability_blocked = await require_capability(ctx.session, ctx.company_id, capability)
  if capability_blocked is not None:
    return capability_blocked
  rl = await check_rate_limit(prefix=prefix, identifier=ctx.user_id, max_requests=limit["max_requests"], window_ms=limit["window_ms"])
  return None if rl.ok else rl.response


def _active_connections(spec: FeedConnectorSpec, company_id: str, connection_id: object) -> Select[Any]:
  c = spec.table.c
  statement = select(spec.table).where(c.company_id == _uuid(company_id), c.status == "active")
  return statement.where(c.id == _uuid(connection_id)) if isinstance(connection_id, str) else statement


# ── Which connection is current ──────────────────────────────────────────────────────────────────────────────────────


def current_connections[R: Mapping[str, Any]](rows: Sequence[R], store_of: Callable[[R], Hashable] = lambda _row: None) -> list[R]:
  """The connections a company holds now, from its connect attempts (newest first): per store, every active row, or else
  the newest attempt unless it was revoked. An older attempt on the same store is history: a store that failed to connect
  several times and then connected is one connection, not one plus a pile of errors (crm#2056). Original order is kept."""
  by_store: dict[Hashable, list[int]] = {}
  for index, row in enumerate(rows):
    by_store.setdefault(store_of(row), []).append(index)
  kept: set[int] = set()
  for attempts in by_store.values():
    active = [index for index in attempts if rows[index]["status"] == "active"]
    if active:
      kept.update(active)
    elif rows[attempts[0]]["status"] != "revoked":
      kept.add(attempts[0])
  return [row for index, row in enumerate(rows) if index in kept]


def last_disconnected[R: Mapping[str, Any]](rows: Sequence[R]) -> R | None:
  """What GET /status shows when no connection is current: the newest row when it was a connection that has since been
  disconnected, so the panel can say so. A removed failed attempt never connected and is not shown again."""
  return rows[0] if rows and rows[0].get("connected_at") else None


# ── The routes ───────────────────────────────────────────────────────────────────────────────────────────────────────


def feed_status_route(spec: FeedConnectorSpec) -> ApiRouteDefinition:
  """GET /status for a connector with one connection per company: the active row, or else the most recent attempt so the
  panel can show its pending or error state, or else a disconnected connection (last_disconnected)."""

  async def handler(_request: Request, ctx: ExtensionContext | None) -> Response:
    ctx = _company_ctx(ctx)
    c = spec.table.c
    rows = await _read(
      ctx.session,
      select(*(c[column] for column in spec.status_columns)).where(c.company_id == _uuid(ctx.company_id)).order_by(c.created_at.desc()).limit(10),
    )
    current = current_connections(rows)
    return JSONResponse({"configured": spec.is_configured(), "connection": current[0] if current else last_disconnected(rows)})

  return ApiRouteDefinition(method="GET", path="/status", handler=handler)


def feed_sync_route(spec: FeedConnectorSpec) -> ApiRouteDefinition:
  """POST /sync ("Synka nu"): every active connection of the company, or the one named by connection_id, within one time
  budget. The button ignores transaction_sync_enabled (that flag gates the nightly cron): pressing it IS the opt-in."""

  async def handler(request: Request, ctx: ExtensionContext | None) -> Response:
    ctx = _company_ctx(ctx)
    gated = await _feature_gate(ctx, spec.capability, f"{spec.extension_id}:sync", RATE_LIMIT_SYNC)
    if gated is not None:
      return gated

    body = await _body(request)
    cursor = spec.table.c[spec.cursor_column]
    connections = await _read(ctx.session, _active_connections(spec, ctx.company_id, body.get("connection_id")).order_by(cursor.asc().nulls_first()))
    if not connections:
      return JSONResponse({"error": spec.not_connected_message}, 404)

    deadline_ms = _budget_deadline(spec)
    # One entry per processed connection, plus an explicit skipped count: a run that only reported its last summary hid
    # per-connection failures and reported success for zero work when the deadline expired early.
    results: list[dict[str, Any]] = []
    skipped = 0
    try:
      for connection in connections:
        if deadline_ms is not None and _now_ms() >= deadline_ms:
          skipped += 1
          continue
        results.append({"connection_id": connection["id"], "summary": await spec.sync(ctx.session, connection, deadline_ms)})
        await ctx.session.commit()
    except Exception as error:
      await recover_transaction(ctx.session)
      ctx.log.error(f"[{spec.extension_id}] Manual sync failed", {"message": _message(error)})  # noqa: TRY400 - the TS log.error
      # A sync that says why in Swedish (a history no run gets through) answers that, not a "try again" that would fail the
      # same way.
      return JSONResponse({"error": user_facing_failure(error, _SYNC_FAILED_MESSAGE)}, 502)

    if results and all(r["summary"].get("locked") for r in results):
      return JSONResponse({"error": _LOCKED_MESSAGE}, 409)
    return JSONResponse(
      {
        "success": True,
        "results": results,
        "skipped": skipped,
        # The panel's toast reads one summary: it syncs one connection at a time.
        "transactions": results[-1]["summary"] if results else None,
      }
    )

  return ApiRouteDefinition(method="POST", path="/sync", handler=handler)


type FeedBackfillRefusal = BackfillDateError | Literal["not_connected", "several_connections", "ledger_unreadable", "cursor_unsaved", "locked", "sync_failed"]
"""Why a backfill did not run, for a door that answers in codes instead of HTTP."""


@dataclass(frozen=True, slots=True)
class FeedBackfillDone:
  connection_id: str
  from_: str | None
  """The cursor the run started from; None when the books already hold every day asked for."""
  booked_through: str | None
  """The last day the books already held, when it moved the start (crm#1386)."""
  summary: FeedSyncSummary


@dataclass(frozen=True, slots=True)
class FeedBackfillRefused:
  status: int
  error: str
  reason: FeedBackfillRefusal


async def _move_cursor(session: AsyncSession, spec: FeedConnectorSpec, company_id: str, connection_id: str, iso: str | None, *, starting: bool) -> None:
  c = spec.table.c
  statement = update(spec.table).where(c.id == _uuid(connection_id), c.company_id == _uuid(company_id))
  values: dict[str, Any] = {spec.cursor_column: None if iso is None else datetime.fromisoformat(iso)}
  if starting:
    statement = statement.where(c.status == "active")
    values["error_message"] = None
  async with session.begin_nested():
    await session.execute(statement.values(values))


async def run_feed_backfill(
  spec: FeedConnectorSpec,
  *,
  session: AsyncSession,
  company_id: str,
  log: ExtensionLogger,
  from_: object,
  connection_id: object = None,
  include_booked: object = None,
) -> FeedBackfillDone | FeedBackfillRefused:
  """Move the cursor back to the chosen day ('YYYY-MM-DD', validated here) and sync from there. The cursor is the start
  date, so a backfill is just the cursor moved back: no second column that could disagree with it. The run pushes it
  forward again, and the ingest dedups on external_id, so re-reading an already imported range changes nothing.

  External-id dedup only knows rows the feed itself imported. A period the books already hold (a migrated ledger, a
  hand-entered samlingsverifikat on the settlement account) would come back as unbooked rows that book the same money
  twice, so the start never reaches into it unless the caller says include_booked (crm#1386,
  api.bookkeeping.ledger_coverage). When every day asked for is already in the books the cursor stays where it is and the
  run is an ordinary sync."""
  parsed = parse_backfill_from(from_, spec.max_backfill_years)
  if "error" in parsed:
    refusal: BackfillDateError = parsed["error"]  # type: ignore[assignment]
    return FeedBackfillRefused(400, backfill_date_error_message(refusal, spec.max_backfill_years), refusal)
  requested_day = parsed["iso"][:10]

  # A start date belongs to one connection: connection_id may be omitted only when the company has a single active one.
  connections = await _read(session, _active_connections(spec, company_id, connection_id).limit(2))
  if not connections:
    return FeedBackfillRefused(404, spec.not_connected_message, "not_connected")
  if len(connections) > 1:
    return FeedBackfillRefused(400, "Flera anslutningar är aktiva. Ange vilken som ska hämtas (connection_id).", "several_connections")
  connection = connections[0]
  previous_cursor: str | None = connection[spec.cursor_column]

  booked_through: str | None = None
  if include_booked is not True:
    try:
      async with session.begin_nested():
        booked_through = await ledger_covered_through(session, company_id, spec.settlement_accounts, requested_day)
    except Exception as error:
      log.error(f"[{spec.extension_id}] Could not read the books before a backfill", {"message": _message(error), "connection_id": connection["id"]})  # noqa: TRY400 - the TS log.error
      return FeedBackfillRefused(500, "Kunde inte läsa bokföringen. Försök igen.", "ledger_unreadable")
  start_day = add_days_iso(booked_through, 1) if booked_through else requested_day
  # Every day asked for is already in the books: nothing older to fetch.
  cursor_iso: str | None = None
  if start_day <= today_iso_stockholm():
    cursor_iso = spec.backfill_cursor(start_day) if spec.backfill_cursor else f"{start_day}T00:00:00.000Z"

  if cursor_iso is not None:
    try:
      await _move_cursor(session, spec, company_id, connection["id"], cursor_iso, starting=True)
    except DBAPIError as error:
      log.error(f"[{spec.extension_id}] Failed to move the sync cursor for backfill", {"message": _message(error), "connection_id": connection["id"]})  # noqa: TRY400 - the TS log.error
      return FeedBackfillRefused(500, "Kunde inte spara startdatumet. Försök igen.", "cursor_unsaved")
    await session.commit()

  try:
    summary = await spec.sync(session, connection if cursor_iso is None else {**connection, spec.cursor_column: cursor_iso}, _budget_deadline(spec))
    if summary.get("locked"):
      # Nothing ran, and the concurrent run holds its own cursor in memory: leaving the date in place would let it overwrite
      # the backfill silently. Put the cursor back and let the user retry.
      if cursor_iso is not None:
        with suppress(DBAPIError):
          await _move_cursor(session, spec, company_id, connection["id"], previous_cursor, starting=False)
      return FeedBackfillRefused(409, _LOCKED_MESSAGE, "locked")
    return FeedBackfillDone(connection["id"], cursor_iso, booked_through, summary)
  except Exception as error:
    # The cursor stays at the chosen date on purpose: the next run resumes the backfill from where this one failed.
    await recover_transaction(session)
    log.error(f"[{spec.extension_id}] Backfill sync failed", {"message": _message(error), "connection_id": connection["id"]})  # noqa: TRY400 - the TS log.error
    return FeedBackfillRefused(502, user_facing_failure(error, _SYNC_FAILED_MESSAGE), "sync_failed")


def feed_backfill_route(spec: FeedConnectorSpec) -> ApiRouteDefinition:
  """POST /backfill: the panel's "Hämta äldre" (run_feed_backfill). Body: `{ from, connection_id?, include_booked? }`."""

  async def handler(request: Request, ctx: ExtensionContext | None) -> Response:
    ctx = _company_ctx(ctx)
    gated = await _feature_gate(ctx, spec.capability, f"{spec.extension_id}:backfill", RATE_LIMIT_BACKFILL)
    if gated is not None:
      return gated

    body = await _body(request)
    result = await run_feed_backfill(
      spec,
      session=ctx.session,
      company_id=ctx.company_id,
      log=ctx.log,
      from_=body.get("from"),
      connection_id=body.get("connection_id"),
      include_booked=body.get("include_booked"),
    )
    if isinstance(result, FeedBackfillRefused):
      return JSONResponse({"error": result.error}, result.status)
    return JSONResponse(
      {
        "success": True,
        "from": result.from_,
        "booked_through": result.booked_through,
        "connection_id": result.connection_id,
        "transactions": result.summary,
      }
    )

  return ApiRouteDefinition(method="POST", path="/backfill", handler=handler)


def feed_transaction_sync_route(spec: FeedConnectorSpec) -> ApiRouteDefinition:
  """POST /transaction-sync: switch the nightly sync on or off."""

  async def handler(request: Request, ctx: ExtensionContext | None) -> Response:
    ctx = _company_ctx(ctx)
    gated = await _feature_gate(ctx, spec.capability, f"{spec.extension_id}:transaction-sync-toggle", RATE_LIMIT_SYNC)
    if gated is not None:
      return gated

    body = await _body(request)
    enabled, connection_id = body.get("enabled"), body.get("connection_id")
    if not isinstance(enabled, bool):
      return JSONResponse({"error": "enabled (boolean) krävs."}, 400)

    c = spec.table.c
    statement = update(spec.table).where(c.company_id == _uuid(ctx.company_id), c.status == "active")
    if isinstance(connection_id, str):
      statement = statement.where(c.id == _uuid(connection_id))
    try:
      async with ctx.session.begin_nested():
        updated = (await ctx.session.execute(statement.values(transaction_sync_enabled=enabled).returning(c.id))).all()
    except DBAPIError:
      return JSONResponse({"error": "Kunde inte spara inställningen. Försök igen."}, 500)
    if not updated:
      return JSONResponse({"error": spec.not_connected_message}, 404)
    return JSONResponse({"success": True, "enabled": enabled})

  return ApiRouteDefinition(method="POST", path="/transaction-sync", handler=handler)


def feed_disconnect_route(spec: FeedConnectorSpec) -> ApiRouteDefinition:
  """DELETE /disconnect: best-effort revoke at the provider, then drop our copy of the credentials outright (nothing reads
  them after revoke, and a reconnect inserts a fresh row). The row itself stays as the audit trail."""

  async def handler(request: Request, ctx: ExtensionContext | None) -> Response:
    ctx = _company_ctx(ctx)
    rl = await check_rate_limit(prefix=f"{spec.extension_id}:disconnect", identifier=ctx.user_id, **RATE_LIMIT_DISCONNECT)
    if not rl.ok:
      assert rl.response is not None
      return rl.response

    connection_id = (await _body(request)).get("connection_id")
    c = spec.table.c
    lookup = select(c.id, c.status, *(c[column] for column in spec.disconnect.columns)).where(c.company_id == _uuid(ctx.company_id))
    if isinstance(connection_id, str):
      lookup = lookup.where(c.id == _uuid(connection_id))
    else:
      lookup = lookup.where(c.status != "revoked").order_by(c.created_at.desc())
    rows = await _read(ctx.session, lookup.limit(1))
    if not rows:
      return JSONResponse({"error": "Connection not found"}, 404)
    connection = rows[0]

    if spec.disconnect.revoke_remote is not None:
      try:
        await spec.disconnect.revoke_remote(connection, ctx.log)
      except Exception as error:
        ctx.log.warn(f"[{spec.extension_id}] Remote revoke failed; continuing local revoke", {"message": _message(error), "connection_id": connection["id"]})

    try:
      async with ctx.session.begin_nested():
        await ctx.session.execute(
          update(spec.table)
          .where(c.id == _uuid(connection["id"]), c.company_id == _uuid(ctx.company_id))
          .values({"status": "revoked", **dict.fromkeys(spec.disconnect.clear_columns), "disconnected_at": datetime.now(UTC)})
        )
    except DBAPIError as error:
      ctx.log.error(f"[{spec.extension_id}] Failed to mark connection revoked", {"message": _message(error), "connection_id": connection["id"]})  # noqa: TRY400 - the TS log.error
      return JSONResponse({"error": "Kunde inte koppla från. Försök igen."}, 500)
    await ctx.session.commit()

    try:
      await ctx.emit(
        event(
          spec.disconnect.event_type.model_validate(
            {
              "connection_id": connection["id"],
              **spec.disconnect.event_identity(connection),
              "reason": "user",
              "user_id": ctx.user_id,
              "company_id": ctx.company_id,
            }
          )
        )
      )
    except Exception:
      # Audit event failure must not block the disconnect itself.
      await recover_transaction(ctx.session)

    return JSONResponse({"success": True})

  return ApiRouteDefinition(method="DELETE", path="/disconnect", handler=handler)


def feed_connector_routes(spec: FeedConnectorSpec) -> list[ApiRouteDefinition]:
  """The five shared routes a single-connection connector serves, status first."""
  return [
    feed_status_route(spec),
    feed_sync_route(spec),
    feed_backfill_route(spec),
    feed_transaction_sync_route(spec),
    feed_disconnect_route(spec),
  ]
