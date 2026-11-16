"""Read every row of a paged query (port of src/lib/supabase/fetch-all.ts).

Accounted paged through PostgREST's 1000-row cap with `.range(from, to)`. A SQLAlchemy query has no such cap, so a
ported reader that runs one SELECT does not need this; it is kept, with Accounted's contract, for readers that page
on purpose (a range-driven source, an upstream API) and for ports that keep a TS call site's shape.

**Ordering invariant:** any query that can return more than PAGE_SIZE rows MUST order on a unique column: without a
stable total order, rows on a page boundary are silently duplicated and/or skipped across pages. `dedupe_by` is a
safety net for duplicates, not the fix.

`query_fn(from_, to)` answers `{"data": rows | None, "error": error | None}`, the PostgREST result shape; an error is
raised through `db_error(error, None)`, which keeps the driver's SQLSTATE and its message verbatim.
"""

from collections.abc import Awaitable, Callable, Hashable, Mapping, Sequence
from typing import Any

import structlog

from api.common.db_error import db_error

log = structlog.get_logger("fetch-all")

PAGE_SIZE = 1000

type PageResult[T] = Mapping[str, Sequence[T] | Any | None]


async def fetch_all_rows[T](
  query_fn: Callable[[int, int], Awaitable[PageResult[T]]],
  *,
  dedupe_by: Callable[[T], Hashable] | None = None,
) -> list[T]:
  all_rows: list[T] = []
  from_ = 0
  pages = 0

  while True:
    result = await query_fn(from_, from_ + PAGE_SIZE - 1)
    error = result.get("error")
    data = result.get("data")
    # The SQLSTATE is kept (a statement timeout stays the retryable TRANSIENT_ERROR) and the message stays verbatim.
    if error:
      raise db_error(error, None)
    if not data:
      break
    all_rows.extend(data)
    pages += 1
    if len(data) < PAGE_SIZE:
      break
    from_ += PAGE_SIZE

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
