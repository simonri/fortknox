"""One run of the vendor-logo cron: queue the domains the last year's vendors name, then fetch the ones that are due, a
few at a time (port of src/lib/vendor-logos/run.ts). Worker only. Returns counts; nothing it logs names a company or a
vendor.

Every write is a transaction of its own, as each was a request of its own in Accounted: a run that dies keeps what it
fetched, and no transaction stays open while a website answers.
"""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Iterable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.companies import public_files
from api.parties.vendor_logos.collect import collect_candidate_domains
from api.parties.vendor_logos.excluded import is_excluded_domain
from api.parties.vendor_logos.fetch import FetchOutcome, fetch_vendor_icon
from api.parties.vendor_logos.repository import VendorLogoRepository
from api.parties.vendor_logos.schedule import LOGO_BUCKET, DueLogo, next_state, storage_path_for

FETCH_LIMIT = 50
FETCH_CONCURRENCY = 4
# Stop starting new domains after this long, well inside the actor's time limit.
RUN_BUDGET_MS = 240_000
INSERT_CHUNK = 500

type SessionMaker = Callable[[], AbstractAsyncContextManager[AsyncSession]]
"""Opens a session that commits when its block ends (api.worker.AsyncSessionMaker)."""


class CollectSummary(TypedDict):
  suppliers: int
  documents: int
  transactions: int


class RunSummary(TypedDict):
  collected: int
  queued: int
  read: CollectSummary | None
  due: int
  found: int
  missing: int
  blocked: int
  excluded: int
  retry: int
  failed: int
  deferred: int


async def queue_domains(sessions: SessionMaker, domains: Iterable[str]) -> int:
  """Queue domains the table does not hold yet; known rows are left alone. Returns how many were sent."""
  rows = [d for d in domains if not is_excluded_domain(d)]
  for i in range(0, len(rows), INSERT_CHUNK):
    try:
      async with sessions() as session:
        await VendorLogoRepository(session).queue(rows[i : i + INSERT_CHUNK])
    except Exception:
      # The database's own error would carry the domains.
      raise RuntimeError("vendor_logos queue failed") from None
  return len(rows)


async def _pool[T](items: Sequence[T], concurrency: int, work: Callable[[T], Awaitable[None]]) -> None:
  """Run `work` over `items`, at most `concurrency` at a time."""
  remaining = iter(items)

  async def worker() -> None:
    for item in remaining:
      await work(item)

  await asyncio.gather(*(worker() for _ in range(min(concurrency, len(items)))))


async def run_vendor_logos(
  sessions: SessionMaker,
  *,
  collect: bool,
  limit: int = FETCH_LIMIT,
  concurrency: int = FETCH_CONCURRENCY,
  budget_ms: int = RUN_BUDGET_MS,
  fetch_icon: Callable[[str], Awaitable[FetchOutcome]] = fetch_vendor_icon,
  now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> RunSummary:
  started = now()
  summary: RunSummary = {
    "collected": 0,
    "queued": 0,
    "read": None,
    "due": 0,
    "found": 0,
    "missing": 0,
    "blocked": 0,
    "excluded": 0,
    "retry": 0,
    "failed": 0,
    "deferred": 0,
  }

  if collect:
    async with sessions() as session:
      domains, counts = await collect_candidate_domains(session, now())
    summary["collected"] = len(domains)
    summary["read"] = {"suppliers": counts.suppliers, "documents": counts.documents, "transactions": counts.transactions}
    summary["queued"] = await queue_domains(sessions, domains)

  try:
    async with sessions() as session:
      due = await VendorLogoRepository(session).due(now(), limit)
  except Exception:
    raise RuntimeError("vendor_logos due read failed") from None
  summary["due"] = len(due)

  async def write(row: DueLogo, outcome: FetchOutcome) -> None:
    async with sessions() as session:
      await VendorLogoRepository(session).write_state(row.domain, next_state(row, outcome, now()))

  async def fetch_one(row: DueLogo) -> None:
    if (now() - started).total_seconds() * 1000 > budget_ms:
      summary["deferred"] += 1
      return
    try:
      outcome = FetchOutcome("excluded") if is_excluded_domain(row.domain) else await fetch_icon(row.domain)
      if outcome.icon is not None:
        await public_files.upload(LOGO_BUCKET, storage_path_for(outcome.icon.sha256), outcome.icon.png, "image/png")
      await write(row, outcome)
      summary[outcome.status] += 1  # type: ignore[literal-required]
    except Exception:
      # Our side failed (storage, the database): count it as an attempt so the row waits a day.
      summary["failed"] += 1
      with contextlib.suppress(Exception):
        await write(row, FetchOutcome("retry", "internal"))

  await _pool(due, concurrency, fetch_one)
  return summary
