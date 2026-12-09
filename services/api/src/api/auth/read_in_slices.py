"""A read by id list, one request per slice of ids (port of src/lib/supabase/read-in-slices.ts).

Accounted sliced because supabase-js puts an `.in()` list in the GET query string and a gateway refuses a long one
(Kong's 8 KB header buffer answers 414, hosted Supabase stops at about 16 KB). A SQLAlchemy `= ANY(:ids)` has no such
limit, so a ported reader that runs one SELECT does not need this; it is kept, with Accounted's contract, for ports
that keep a TS call site's shape (the `{data, error}` answer several reads in one gather rely on).
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from api.common.utils import chunk

ID_READ_CHUNK = 100
"""Ids per read: 100 uuids are about 3.9 KB of query string, under half of the stricter gateway limit. The one slice
size for id reads."""


@dataclass(slots=True)
class SlicedRead[Row]:
  """The rows of every slice, or the error of the first slice that failed (with no rows)."""

  data: list[Row] = field(default_factory=list)
  error: Any = None


async def read_in_slices[Row](ids: Sequence[str], read: Callable[[list[str]], Awaitable[Mapping[str, Any]]]) -> SlicedRead[Row]:
  """Read `ids` one slice of ID_READ_CHUNK at a time, the rows merged in slice order. `read(slice)` answers
  `{"data": rows | None, "error": error | None}`. The first slice that fails, with an error or by raising, answers for
  the whole read with no rows, and no further slice is read. A read with an order or a limit over the whole list sorts
  and cuts the merged rows itself."""
  data: list[Row] = []
  for part in chunk(ids, ID_READ_CHUNK):
    try:
      result = await read(part)
    except Exception as e:
      return SlicedRead([], e)
    if result.get("error"):
      return SlicedRead([], result["error"])
    data.extend(result.get("data") or [])
  return SlicedRead(data, None)
