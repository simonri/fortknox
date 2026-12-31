"""Reading a till's closed business days through Connect and storing them (port of src/lib/pos-sales/sync.ts).

A run holds the connection's lease, so the cron and a person pressing "Hämta" never call the provider for one venue at the same
time (the provider's limit is per venue). Per run, at most `max_calls` days:

  1. every closed day not yet fetched, oldest first, from sync_from (the cursor synced_through only moves over days fetched
     without a gap);
  2. once more, the latest closed day and the one before while they are unbooked, at least 18 hours after their last fetch, to
     catch receipts the venue closed late or refunded the next morning.

A booked day is never rewritten: a fetch that answers something else marks it changed_after_booking and records the new hash, for a
person to look at.

The lease claim and every stored day are committed as they happen, as the TS's separate writes were: another run sees the lease at
once instead of waiting on its row lock, and a later failure keeps the days fetched before it.
"""

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt, db_message, sqlstate
from api.bookkeeping.rows import pg_value
from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.js_json import js_stringify
from api.logging import Logger
from api.webshop_orders.pos_book_day import pos_row
from api.webshop_orders.pos_business_day import dates_between, latest_closed_business_day, next_morning_run
from api.webshop_orders.pos_connect_client import POS_ACTION_REQUIRED_CODES, PosConnectDeps, PosConnectError, fetch_pos_day
from api.webshop_orders.pos_evaluate import evaluate_pos_day
from api.webshop_orders.pos_settings import PosSalesSettings, resolve_pos_sales_settings
from api.webshop_orders.pos_types import to_number

_LEASE = timedelta(minutes=5)
_REFRESH_AFTER = timedelta(hours=18)
_MAX_REFRESHES = 3
_MAX_CALLS = 6
"""Six days a run, a run an hour: under the provider's ten calls an hour per venue."""
_CATCH_UP_DELAY = timedelta(minutes=50)
"""The next run is the hourly cron's next tick, so the connection must be due by then: an hour from this sync's start lands minutes
after that tick, and the connection waited two hours. Ten minutes covers a run (its budget is 200 s) with room to spare."""
_BACKOFF_BASE = timedelta(minutes=15)
_BACKOFF_MAX = timedelta(hours=6)
_ACTION_REQUIRED_RETRY = timedelta(hours=6)
_FAILURES_UNTIL_ACTION = 6
"""Failures in a row after which a transient problem needs a person."""
_RATE_LIMITED_CODES = frozenset({"CONNECTOR_POS_PROVIDER_RATE_LIMITED", "CONNECTOR_RATE_LIMITED"})
_RELEASED = datetime.fromtimestamp(0, UTC)

type _StoreOutcome = Literal["inserted", "updated", "unchanged", "changed_after_booking", "booked_unchanged"]
type PosSyncStatus = Literal["synced", "locked", "inactive", "failed"]


@dataclass(slots=True)
class PosSyncResult:
  connection_id: str
  status: PosSyncStatus
  fetched: list[str] = field(default_factory=list)
  """Business days fetched in this run."""
  changed: list[str] = field(default_factory=list)
  """Days whose stored content changed (new, or a different answer)."""
  changed_after_booking: list[str] = field(default_factory=list)
  """Booked days a fetch answered differently."""
  error_code: str | None = None
  retryable: bool | None = None
  stopped_early: bool = False
  """The caller's deadline stopped the run before its plan was done; the next run takes the rest."""


def _rows(result: DbResult, failed: str) -> list[dict[str, Any]]:
  if result.error is not None:
    raise RuntimeError(f"{failed} failed: {db_message(result.error)}") from result.error
  return result.rows


async def _claim_lease(session: AsyncSession, connection_id: str, now: datetime) -> dict[str, Any] | None:
  claimed = await attempt(
    session,
    """UPDATE pos_connections SET lease_until = :until WHERE id = CAST(:id AS uuid) AND status = 'active' AND lease_until < :now
        RETURNING id, company_id, health, sync_from, synced_through, failures_in_row, settings, connection_handle""",
    {"id": connection_id, "until": now + _LEASE, "now": now},
  )
  rows = _rows(claimed, "pos lease claim")
  await session.commit()
  return rows[0] if rows else None


async def store_pos_day(
  session: AsyncSession, connection: Mapping[str, Any], response: Mapping[str, Any], settings: PosSalesSettings, now: datetime
) -> _StoreOutcome:
  """storePosDay: store one fetched day. Never rewrites a booked day's content."""
  day, raw = response["day"], response["raw"]
  read = await attempt(
    session,
    """SELECT id, journal_entry_id, raw_sha256, changed_after_booking, latest_raw_sha256 FROM pos_sales_days
        WHERE connection_id = CAST(:connection AS uuid) AND business_date = CAST(CAST(:date AS text) AS date)""",
    {"connection": str(connection["id"]), "date": day["businessDate"]},
  )
  stored = next(iter(_rows(read, "pos day read")), None)
  if stored is not None and stored["journal_entry_id"]:
    return await _flag_booked_day(session, stored, raw["sha256"], now)

  evaluation = evaluate_pos_day(day, settings)
  values = {
    "currency": day["currency"],
    "status": evaluation.status,
    "reasons": js_stringify(evaluation.reasons),
    **{key: to_number(day["sales"][key]) for key in ("gross", "net", "vat")},
    "tips": to_number(day["tips"]),
    "receipt_count": day["receiptCount"],
    "tenders": js_stringify(pg_value(day["tenders"])),
    "vat_groups": js_stringify(pg_value(day["vatGroups"])),
    "day": js_stringify(pg_value(day)),
    "raw_body": raw["body"],
    "raw_content_type": raw["contentType"],
    "raw_sha256": raw["sha256"],
    "fetched_at": now,
  }

  if stored is not None:
    # Conditional on still being unbooked: a booking that claimed the row a moment ago wins, and this fetch becomes a flag on the
    # booked day.
    updated = await attempt(
      session,
      """UPDATE pos_sales_days SET currency = :currency, status = :status, review_reasons = CAST(:reasons AS jsonb), gross = :gross,
            net = :net, vat = :vat, tips = :tips, receipt_count = :receipt_count, tenders = CAST(:tenders AS jsonb),
            vat_groups = CAST(:vat_groups AS jsonb), day = CAST(:day AS jsonb), raw_body = :raw_body, raw_content_type = :raw_content_type,
            raw_sha256 = :raw_sha256, fetched_at = :fetched_at, fetch_count = fetch_count + 1
          WHERE id = :id AND journal_entry_id IS NULL RETURNING id""",
      values | {"id": stored["id"]},
    )
    if not _rows(updated, "pos day update"):
      return await _flag_booked_day(session, stored, raw["sha256"], now)
    return "unchanged" if stored["raw_sha256"] == raw["sha256"] else "updated"

  inserted = await attempt(
    session,
    """INSERT INTO pos_sales_days (company_id, connection_id, business_date, currency, status, review_reasons, gross, net, vat, tips,
          receipt_count, tenders, vat_groups, day, raw_body, raw_content_type, raw_sha256, fetched_at, fetch_count)
        VALUES (CAST(:company AS uuid), CAST(:connection AS uuid), CAST(CAST(:date AS text) AS date), :currency, :status,
          CAST(:reasons AS jsonb), :gross, :net, :vat, :tips, :receipt_count, CAST(:tenders AS jsonb), CAST(:vat_groups AS jsonb),
          CAST(:day AS jsonb), :raw_body, :raw_content_type, :raw_sha256, :fetched_at, 1)""",
    values | {"company": str(connection["company_id"]), "connection": str(connection["id"]), "date": day["businessDate"]},
  )
  if sqlstate(inserted.error) == "23505":
    # A concurrent run stored the day first: store over it instead.
    return await store_pos_day(session, connection, response, settings, now)
  _rows(inserted, "pos day insert")
  return "inserted"


async def _flag_booked_day(session: AsyncSession, stored: Mapping[str, Any], sha256: str, now: datetime) -> _StoreOutcome:
  """Once flagged, a day stays flagged until a person looks at it."""
  differs = stored["raw_sha256"] != sha256
  flagged = await attempt(
    session,
    """UPDATE pos_sales_days SET latest_fetched_at = :now, changed_after_booking = :changed, latest_raw_sha256 = :latest WHERE id = :id""",
    {
      "id": stored["id"],
      "now": now,
      "changed": differs or stored["changed_after_booking"],
      "latest": sha256 if differs else stored["latest_raw_sha256"],
    },
  )
  _rows(flagged, "pos booked day flag")
  return "changed_after_booking" if differs else "booked_unchanged"


async def _days_to_refresh(session: AsyncSession, connection_id: str, closed: str, now: datetime) -> list[str]:
  """The two latest closed days while unbooked and not fetched for a while."""
  read = await attempt(
    session,
    """SELECT business_date FROM pos_sales_days
        WHERE connection_id = CAST(:id AS uuid) AND journal_entry_id IS NULL AND fetch_count < :max AND fetched_at <= :fetched_before
          AND business_date BETWEEN CAST(CAST(:from AS text) AS date) AND CAST(CAST(:to AS text) AS date)
        ORDER BY business_date""",
    {"id": connection_id, "max": _MAX_REFRESHES, "fetched_before": now - _REFRESH_AFTER, "from": add_days_iso(closed, -1), "to": closed},
  )
  return [day["business_date"].isoformat() for day in _rows(read, "pos refresh read")]


def _failure_health(failures_before: int, err: PosConnectError, now: datetime) -> dict[str, Any]:
  failures = failures_before + 1
  health = "degraded"
  retry_in = min(_BACKOFF_BASE * 2 ** min(failures - 1, 10), _BACKOFF_MAX)
  if err.code in POS_ACTION_REQUIRED_CODES or (not err.retryable and err.code not in _RATE_LIMITED_CODES):
    health, retry_in = "action_required", _ACTION_REQUIRED_RETRY
  elif err.code in _RATE_LIMITED_CODES:
    retry_in = max(timedelta(seconds=err.retry_after_sec or 0), _BACKOFF_BASE)
  elif failures >= _FAILURES_UNTIL_ACTION:
    health = "action_required"
  return {
    "health": health,
    "health_code": err.code,
    "last_error_code": err.code,
    "last_error_at": now,
    "failures_in_row": failures,
    "next_run_at": now + retry_in,
  }


async def _release(session: AsyncSession, connection_id: str, log: Logger, **columns: Any) -> None:
  """The lease given back, with what the run learned. Its holder is the only writer, so the row read at the claim is current."""
  values = {"lease_until": _RELEASED, **columns}
  assignments = ", ".join(f"{column} = :{column}" for column in values)
  released = await attempt(session, f"UPDATE pos_connections SET {assignments} WHERE id = CAST(:id AS uuid)", values | {"id": connection_id})
  if released.error is not None:
    log.error("pos connection release failed", error=db_message(released.error), connectionId=connection_id)
  await session.commit()


async def _plan(
  session: AsyncSession, connection: Mapping[str, Any], closed: str, now: datetime, dates: Sequence[str] | None, max_calls: int
) -> list[tuple[str, bool]]:
  """The days to fetch, each with whether it is one of the missing days the cursor moves over."""
  sync_from, synced_through = connection["sync_from"], connection["synced_through"]
  if dates is not None:
    # A person may fetch any day that has ended, even before the morning hour.
    today = today_iso_stockholm(now)
    return [(day, False) for day in sorted(set(dates)) if sync_from <= day < today]
  start = max(add_days_iso(synced_through, 1), sync_from) if synced_through else sync_from
  missing = dates_between(start, closed, max_calls)
  refresh = [day for day in await _days_to_refresh(session, connection["id"], closed, now) if day not in missing]
  return [*((day, True) for day in missing), *((day, False) for day in refresh)][:max_calls]


async def sync_pos_connection(
  session: AsyncSession,
  connection_id: UUID | str,
  *,
  log: Logger,
  now: datetime | None = None,
  dates: Sequence[str] | None = None,
  max_calls: int | None = None,
  connect: PosConnectDeps | None = None,
  deadline_ms: int | None = None,
) -> PosSyncResult:
  """syncPosConnection. `dates`: these closed days only (a person's "Hämta"), otherwise the plan. `deadline_ms` (epoch ms) is
  checked before each day is fetched; a stopped run releases the lease with what it fetched."""
  now = now or datetime.now(UTC)
  connection_id = str(connection_id)
  result = PosSyncResult(connection_id, "synced")

  leased = await _claim_lease(session, connection_id, now)
  if leased is None:
    read = await attempt(session, "SELECT status FROM pos_connections WHERE id = CAST(:id AS uuid)", {"id": connection_id})
    result.status = "locked" if read.first and read.first["status"] == "active" else "inactive"
    return result

  connection = pos_row(leased)
  settings = resolve_pos_sales_settings(connection["settings"])
  closed = latest_closed_business_day(now)
  plan = await _plan(session, connection, closed, now, dates, _MAX_CALLS if max_calls is None else max_calls)

  synced_through: str | None = connection["synced_through"]
  failure: PosConnectError | None = None
  for day, missing in plan:
    if deadline_ms is not None and time.time() * 1000 >= deadline_ms:
      result.stopped_early = True
      log.info("pos sync stopped on the time budget; the rest is fetched next run", connectionId=connection_id, fetched=len(result.fetched), planned=len(plan))
      break
    try:
      if not connection["connection_handle"]:
        raise PosConnectError("The connection has no handle", code="CONNECTOR_CONNECTION_NOT_OWNED", retryable=False)
      response = await fetch_pos_day(connection["company_id"], connection["connection_handle"], day, connect or PosConnectDeps())
    except PosConnectError as err:
      failure = err
      break
    outcome = await store_pos_day(session, connection, response, settings, now)
    await session.commit()
    result.fetched.append(day)
    if outcome in ("inserted", "updated"):
      result.changed.append(day)
    elif outcome == "changed_after_booking":
      result.changed_after_booking.append(day)
    # The cursor moves only over the gapless run of missing days.
    if missing and (not synced_through or day in (add_days_iso(synced_through, 1), connection["sync_from"])):
      synced_through = day

  if result.stopped_early and not result.fetched:
    # The deadline came before the first day: nothing was learned about the connection, so only the lease is released. Writing "ok"
    # here would clear a connection that waits for a person without a single fetch succeeding.
    await _release(session, connection_id, log, next_run_at=now + _CATCH_UP_DELAY)
    return result

  learned: dict[str, Any]
  if failure is not None:
    result.status, result.error_code, result.retryable = "failed", failure.code, failure.retryable
    log.warning("pos sync failed", connectionId=connection_id, code=failure.code, status=failure.status, retryable=failure.retryable)
    learned = _failure_health(connection["failures_in_row"], failure, now)
    # From here the connection waits for a person, and the days stop arriving until someone acts: reported once, on the turn, not
    # on every six-hourly retry after it.
    if learned["health"] == "action_required" and connection["health"] != "action_required":
      log.error(
        "pos connection needs action; days are no longer fetched",
        connectionId=connection_id,
        companyId=connection["company_id"],
        code=failure.code,
        failuresInRow=learned["failures_in_row"],
      )
  else:
    more_missing = dates is None and (synced_through or add_days_iso(connection["sync_from"], -1)) < closed
    learned = {
      "health": "ok",
      "health_code": None,
      "failures_in_row": 0,
      "last_success_at": now,
      "next_run_at": now + _CATCH_UP_DELAY if more_missing or result.stopped_early else next_morning_run(now),
    }
  await _release(session, connection_id, log, synced_through=date.fromisoformat(synced_through) if synced_through else None, **learned)
  return result


async def reevaluate_pos_days(session: AsyncSession, connection_id: UUID | str, settings: PosSalesSettings) -> int:
  """reevaluatePosDays: the unbooked days of the connection judged again under new settings; how many were judged. A day
  that waited on an account may now be ready."""
  days = await session.execute(
    text("SELECT id, day FROM pos_sales_days WHERE connection_id = CAST(:id AS uuid) AND journal_entry_id IS NULL"), {"id": str(connection_id)}
  )
  judged = 0
  for day_id, day in days.all():
    evaluation = evaluate_pos_day(day, settings)
    await session.execute(
      text("UPDATE pos_sales_days SET status = :status, review_reasons = CAST(:reasons AS jsonb) WHERE id = :id AND journal_entry_id IS NULL"),
      {"id": day_id, "status": evaluation.status, "reasons": js_stringify(evaluation.reasons)},
    )
    judged += 1
  return judged
