"""Read every row of a paged query (port of src/lib/supabase/fetch-all.ts).

Accounted paged through PostgREST's 1000-row cap with `.range(from, to)`. A SQLAlchemy query has no such cap, so a
ported reader that runs one SELECT does not need this; it is kept, with Accounted's contract, for readers that page
on purpose (a range-driven source, an upstream API) and for ports that keep a TS call site's shape.

**Ordering invariant:** any query that can return more than PAGE_SIZE rows MUST order on a unique column: without a
stable total order, rows on a page boundary are silently duplicated and/or skipped across pages. `dedupe_by` is a
safety net for duplicates, not the fix.

`query_fn(from_, to)` builds its query on each call (a later page may be read beside an earlier one) and answers
`{"data": rows | None, "error": error | None}`, the PostgREST result shape; an error is raised through
`db_error(error, None)`, which keeps the driver's SQLSTATE and its message verbatim.
"""

import asyncio
import math
from collections.abc import Awaitable, Callable, Hashable, Mapping, Sequence
from typing import Any

import structlog

from api.common.db_error import db_error

log = structlog.get_logger("fetch-all")

PAGE_SIZE = 1000

# Pages in flight at once after the read has proven large, as Accounted reads them. The first two pages go one by one,
# so a read of at most two pages issues exactly the requests it always did; from the third page on, a read that is
# still full fetches the next pages side by side and keeps them in order. Every page is its own OFFSET query. Opt-in
# here (`pages_in_flight`): a query_fn on one AsyncSession cannot run two statements at once, so the default reads
# one page at a time with the same pages and the same result (DECISIONS 2026-12-05, auth.delta.03).
PAGES_IN_FLIGHT = 3
SEQUENTIAL_PAGES = 2

type PageResult[T] = Mapping[str, Sequence[T] | Any | None]


async def fetch_all_rows[T](
  query_fn: Callable[[int, int], Awaitable[PageResult[T]]],
  *,
  dedupe_by: Callable[[T], Hashable] | None = None,
  max_rows: int | None = None,
  on_first_page: Callable[[list[T]], None] | None = None,
  pages_in_flight: int = 1,
) -> list[T]:
  """Every row of a paged query, in page order.

  `max_rows` stops paging once that many rows are collected and returns at most that many (Accounted's replacement
  for a `.limit(N)` above one page). `on_first_page` is called once with the first page when that page is full, so
  more may follow, before the rest is fetched; never for a result shorter than one page."""
  all_rows: list[T] = []
  from_ = 0
  pages = 0

  async def read_page(start: int) -> list[T]:
    result = await query_fn(start, start + PAGE_SIZE - 1)
    error = result.get("error")
    # The SQLSTATE is kept (a statement timeout stays the retryable TRANSIENT_ERROR) and the message stays verbatim.
    if error:
      raise db_error(error, None)
    return list(result.get("data") or [])

  def cap_reached() -> bool:
    return max_rows is not None and len(all_rows) >= max_rows

  while True:
    # A large read (two full pages behind it): the next pages at once, kept in order, up to the first page that is
    # not full. A page after a short one cannot hold rows (the order is total), so stopping there loses nothing; a cap
    # is never read past.
    if pages < SEQUENTIAL_PAGES:
      in_flight = 1
    else:
      remaining = pages_in_flight if max_rows is None else math.ceil((max_rows - len(all_rows)) / PAGE_SIZE)
      in_flight = max(1, min(pages_in_flight, remaining))
    if in_flight == 1:
      window = [await read_page(from_)]
    else:
      window = await asyncio.gather(*(read_page(from_ + i * PAGE_SIZE) for i in range(in_flight)))
    done = False
    for data in window:
      if not data:
        done = True
        break
      all_rows.extend(data)
      pages += 1
      if len(data) < PAGE_SIZE or cap_reached():
        done = True
        break
      if pages == 1 and on_first_page is not None:
        on_first_page(data)
    if done:
      break
    from_ += in_flight * PAGE_SIZE
  if max_rows is not None and len(all_rows) > max_rows:
    del all_rows[max_rows:]

  # Duplicates are only possible across page boundaries, so single-page results never need the dedup pass.
  if dedupe_by is not None and pages > 1:
    seen: set[Hashable] = set()
    deduped: list[T] = []
    for row in all_rows:
      key = dedupe_by(row)
      if key in seen:
        continue
      seen.add(key)
      deduped.append(row)
    dropped = len(all_rows) - len(deduped)
    if dropped > 0:
      log.warning(
        "fetchAllRows dropped duplicate rows across pages: a paginated query is missing a stable .order() on a unique column",
        dropped=dropped,
        total=len(all_rows),
        pages=pages,
      )
      return deduped

  return all_rows
