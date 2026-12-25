"""Fair ordering of the skattekonto sync (src/lib/skatteverket/sync-order.ts)."""

import math
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime


def order_by_stalest_sync[T](work: Sequence[T], last_synced_at: Mapping[str, str | None], company_id_of: Callable[[T], str]) -> list[T]:
  """Never-synced companies first, then the ones synced longest ago; ties keep their order. With more companies than one run
  processes, a fixed order would starve the tail."""

  def rank(item: T) -> float:
    iso = last_synced_at.get(company_id_of(item))
    if not iso:
      return -math.inf
    try:
      return datetime.fromisoformat(iso).timestamp()
    except ValueError:
      return -math.inf

  return sorted(work, key=rank)
