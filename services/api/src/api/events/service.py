"""The nightly event cleanup (port of src/app/api/events/cleanup/cron/route.ts).

Event data is kept. Business events in event_log (what GET /events serves) and the event outbox are never deleted here;
their rows go only with their company (ON DELETE CASCADE). prune_delivery_events and prune_event_outbox stay in the
database and nothing calls them.

What can name a person stays in an event for 30 days: as long as the webhooks retry it and GET /events serves it in
full. Then the event keeps its ids, dates, amounts, statuses and codes, and loses names, e-mail addresses, addresses and
other text (remove_event_personal_details; the database defines both the 30 days and what stays).

Agent telemetry (mcp.*, agent.*) is the one thing deleted: API and agent call metadata is kept 180 days and after that
only as anonymous daily counts (ropa id mcp.telemetry).

1. Take the personal details out of events past 30 days, a batch per call, until none is left.
2. Roll whole days of telemetry into anonymous daily counts that are kept (rollup_agent_telemetry).
3. Delete telemetry past 180 days, only when step 2 succeeded: a telemetry day is never purged before it is counted.

No call is started after TIME_BUDGET_S; what was not started is named in `deferred` and done by the next night's run,
which starts from the same cutoffs.

Each call is a transaction of its own, as each PostgREST request was: the caller's `commit` runs after every call that
succeeded, so a run cut short (a failure, or the worker's time limit) keeps every call it finished. Steps 1 and 3 run
under the 8 s statement_timeout PostgREST's login role gave them; the rollup sets its own 30 s.
"""

import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.events import retention
from api.logging import Logger

TIME_BUDGET_S = 250.0
TELEMETRY_RETENTION_DAYS = 180
ROLLUP_MAX_CALLS = 7

PERSONAL_DETAILS_BATCH = 2000
"""Rows of each table one call of step 1 takes: about a second of work, far inside the 8 s statement timeout."""

PERSONAL_DETAILS_MAX_CALLS = 40
"""Calls of step 1 per run: a night's events take a few; the cap leaves the telemetry steps their time after missed
nights."""


@dataclass(frozen=True, slots=True)
class TelemetryPrefix:
  like: str
  from_: str
  to: str


TELEMETRY_PREFIXES: tuple[TelemetryPrefix, ...] = (
  TelemetryPrefix(like="mcp.%", from_="mcp", to="mcq"),
  TelemetryPrefix(like="agent.%", from_="agent", to="agenu"),
)
"""The telemetry the purge deletes, one delete per prefix. `like` is the set itself; the range around it lets the
(event_type, created_at) index serve the delete, which a LIKE alone cannot under the database's collation. Every type
that matches `like` sorts inside [from, to)."""

ROLE_STATEMENT_TIMEOUT = "8s"
"""The statement_timeout the `authenticator` login role set on every PostgREST request (service_role has none)."""

_DELETE_TELEMETRY = text("DELETE FROM event_log WHERE event_type >= :from_ AND event_type < :to AND event_type LIKE :like AND created_at < :cutoff")


@asynccontextmanager
async def _call(session: AsyncSession, commit: Callable[[], Awaitable[None]], *, statement_timeout: str | None = None) -> AsyncIterator[None]:
  """One call of the cleanup as a transaction of its own: a savepoint that a failure rolls back, then the commit."""
  async with session.begin_nested():
    if statement_timeout is not None:
      await session.execute(text("SELECT set_config('statement_timeout', :t, true)"), {"t": statement_timeout})
    yield
  await commit()


@dataclass(slots=True)
class CleanupResult:
  telemetry_cutoff: datetime
  removed_personal_details: int = 0
  deleted_telemetry: int = 0
  rolled_up_days: int = 0
  deferred: list[str] = field(default_factory=list)
  failure: Exception | None = None


async def cleanup_event_log(
  session: AsyncSession,
  log: Logger,
  *,
  commit: Callable[[], Awaitable[None]],
  now: Callable[[], datetime] = lambda: datetime.now(UTC),
  clock: Callable[[], float] = time.monotonic,
  started_at: float | None = None,
) -> CleanupResult:
  """Run the three steps. Each call runs in a savepoint, and `commit` (the caller's session.commit) ends its
  transaction once the call succeeded. A failed step is logged and recorded in `failure` (the first one), never
  raised."""
  deadline = (clock() if started_at is None else started_at) + TIME_BUDGET_S
  # `setDate(getDate() - n)`: n calendar days back (a UTC process, so no DST shift).
  telemetry_cutoff = now() - timedelta(days=TELEMETRY_RETENTION_DAYS)
  result = CleanupResult(telemetry_cutoff=telemetry_cutoff)

  def out_of_time(step: str) -> bool:
    if clock() < deadline:
      return False
    if step not in result.deferred:
      result.deferred.append(step)
    return True

  # 1. A call does one batch of each table and answers the rows it changed; 0 means none is left. A failed call ends
  # the step: the next night starts where this one stopped. Independent of the telemetry steps.
  personal_details_error: Exception | None = None
  call = 0
  while True:
    if call == PERSONAL_DETAILS_MAX_CALLS:
      result.deferred.append("personal_details")
      break
    call += 1
    if out_of_time("personal_details"):
      break
    try:
      async with _call(session, commit, statement_timeout=ROLE_STATEMENT_TIMEOUT):
        removed = await retention.remove_event_personal_details(session, p_limit=PERSONAL_DETAILS_BATCH)
    except Exception as error:
      personal_details_error = error
      log.exception("removing personal details from events failed")
      break
    n = removed if isinstance(removed, int) else 0
    result.removed_personal_details += n
    if n == 0:
      break

  # 2. One day per call keeps each call inside its 30 s budget; the loop catches up after missed nights. 181 days: the
  # 180-day cutoff plus the day the last purge may have cut into, which must not be rolled from a partial set of rows.
  rollup_since = now() - timedelta(days=TELEMETRY_RETENTION_DAYS + 1)
  rollup_error: Exception | None = None
  for _ in range(ROLLUP_MAX_CALLS):
    if out_of_time("rollup"):
      break
    try:
      async with _call(session, commit):
        rolled = await retention.rollup_agent_telemetry(session, p_since=rollup_since, p_max_days=1)
    except Exception as error:
      rollup_error = error
      log.exception("agent telemetry rollup failed; telemetry purge skipped")
      break
    n = rolled if isinstance(rolled, int) else 0
    result.rolled_up_days += n
    if n == 0:
      break

  # 3. Telemetry past 180 days, and nothing else. A rollup cut short by the clock skips the purge like a failed one.
  # The prefixes are independent: one failing does not stop the other.
  telemetry_error: Exception | None = None
  if rollup_error is None and "rollup" not in result.deferred:
    for prefix in TELEMETRY_PREFIXES:
      if out_of_time("telemetry_purge"):
        break
      try:
        async with _call(session, commit, statement_timeout=ROLE_STATEMENT_TIMEOUT):
          deleted = await session.execute(_DELETE_TELEMETRY, {"from_": prefix.from_, "to": prefix.to, "like": prefix.like, "cutoff": telemetry_cutoff})
      except Exception as error:
        telemetry_error = telemetry_error or error
        log.exception("event log telemetry cleanup failed", prefix=prefix.like)
        continue
      result.deleted_telemetry += deleted.rowcount or 0  # type: ignore[attr-defined]

  result.failure = personal_details_error or rollup_error or telemetry_error
  return result
