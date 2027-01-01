"""The order several proposals approved together are committed in: oldest staged first, whatever order the caller named them in
(port of src/lib/pending-operations/commit-order.ts).

An agent stages the steps of one job in sequence (register a supplier invoice, book it, pay it), and voucher numbers are drawn
in commit order. The approval list shows the newest proposal first, so the caller's order would number a series against its
dates. created_at is compared as text, every row in the same UTC notation. Ids staged at the same instant keep the order they
were given in, and an id without a row sorts last so the caller still reports it.
"""

from collections.abc import Mapping, Sequence
from typing import Any


def oldest_staged_first(ids: Sequence[str], operations_by_id: Mapping[str, Mapping[str, Any]]) -> list[str]:
  def key(id_: str) -> tuple[bool, str]:
    at = operations_by_id.get(id_, {}).get("created_at")
    return at is None, at or ""

  return sorted(ids, key=key)
