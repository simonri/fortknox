"""Orders the sync skipped because their currency could not be resolved (order_currency.py), kept durably per store until a
later sync imports them (src/extensions/general/woocommerce/lib/skipped-orders.ts).

Why durable: the sync cursor moves past a skipped order (holding it would stall the whole feed on data only the store can fix),
so the per-run toast and the log were the only trace of an affärshändelse that never reached the Orders page. Every one of them
has to reach the books (BFL), so the list stays visible in the settings panel until the order imports.

Storage: extension_data (extension_id 'woocommerce'), one row per store. Keyed by the store scope, not the connection id: a
reconnect after a revoked key is a new connection row, and the list must survive it."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from api.accounts.ops import sqlstate
from api.common.js_error import js_slice
from api.woocommerce.types import SkippedCurrencyOrder, SkippedOrdersStatus

if TYPE_CHECKING:
  from api.woocommerce.repository import WooCommerceRepository

WOO_EXTENSION_ID = "woocommerce"
SKIPPED_ORDERS_STATUS_LIMIT = 50
"""How many entries GET /status hands the panel; the count is always exact."""
SKIPPED_ORDERS_WRITE_ATTEMPTS = 5
"""Read-merge-write rounds before giving up on a contended row."""

_MAX_CURRENCY_LENGTH = 32
"""Longest raw currency value kept (it is plugin output, not trusted)."""
_UNIQUE_VIOLATION = "23505"
"""Another run inserted the row first."""


class SkippedSighting(TypedDict):
  """One sighting of an order whose currency could not be resolved."""

  order_id: int
  order_number: str
  order_date: str | None
  currency: str


@dataclass(frozen=True, slots=True, kw_only=True)
class SkippedOrdersChange:
  """One page's delta to the list: never a whole list, so two runs merge."""

  sighted: Sequence[SkippedSighting] = ()
  resolved_order_ids: Sequence[int] = ()


type SkippedOrdersWriteResult = Literal["written", "unchanged", "failed", "contended"]
"""'failed' and 'contended' both mean the delta is NOT stored; the caller holds its cursor exactly as for a failed write."""


def skipped_orders_key(store_scope: str) -> str:
  return f"skipped_currency_orders:{store_scope}"


def _is_entry(value: Any) -> bool:
  if not isinstance(value, dict):
    return False
  order_id = value.get("order_id")
  return (
    isinstance(order_id, (int, float))
    and not isinstance(order_id, bool)
    and "order_date" in value
    and (value["order_date"] is None or isinstance(value["order_date"], str))
    and all(isinstance(value.get(key), str) for key in ("order_number", "currency", "first_seen_at", "last_seen_at"))
  )


def parse_skipped_orders(value: Any) -> list[SkippedCurrencyOrder]:
  """Read a stored value defensively: anything malformed is dropped."""
  orders = value.get("orders") if isinstance(value, dict) else None
  return [entry for entry in orders if _is_entry(entry)] if isinstance(orders, list) else []


def merge_skipped_orders(existing: Sequence[SkippedCurrencyOrder], change: SkippedOrdersChange, now_iso: str) -> list[SkippedCurrencyOrder]:
  """The list after one page of a sync: resolved orders leave, sighted orders are added or refreshed (first_seen_at kept, the rest from
  the latest sighting), by order date, then id. An order reported as both is treated as resolved; the sync never reports one order as
  both within a page."""
  resolved = set(change.resolved_order_ids)
  by_id = {entry["order_id"]: entry for entry in existing if entry["order_id"] not in resolved}
  for sighting in change.sighted:
    order_id = sighting["order_id"]
    if order_id in resolved:
      continue
    previous = by_id.get(order_id)
    by_id[order_id] = {
      "order_id": order_id,
      "order_number": sighting["order_number"],
      "order_date": sighting["order_date"],
      "currency": js_slice(sighting["currency"], _MAX_CURRENCY_LENGTH),
      "first_seen_at": previous["first_seen_at"] if previous else now_iso,
      "last_seen_at": now_iso,
    }
  return sorted(by_id.values(), key=lambda entry: (entry["order_date"] or "", entry["order_id"]))


async def apply_skipped_orders_change(
  repository: "WooCommerceRepository",
  user_id: str,
  store_scope: str,
  change: SkippedOrdersChange,
  now_iso: str,
  max_attempts: int = SKIPPED_ORDERS_WRITE_ATTEMPTS,
) -> SkippedOrdersWriteResult:
  """Apply one page's delta to the stored list with compare-and-swap.

  Why CAS: the manual sync, the backfill and the nightly cron can run for one store at the same time. A run that merged into a copy
  read earlier and then replaced the whole value would drop entries another run added in between, and its cursor would then move past
  that page: the lost order is never listed again. So every round re-reads the row, merges THIS page's delta into what is stored now,
  and writes on the condition that the row still carries the updated_at it read (set_updated_at_extension_data bumps it on every
  update). Zero rows matched means another run wrote first: read again and merge again. An absent row is created with a plain insert,
  so two runs racing to create it collide on the unique key instead of one silently replacing the other.

  A read error is an error, never an empty list: merging into an empty list would erase every recorded order. An empty result removes
  the row (an empty one would only be noise), under the same condition."""
  if not change.sighted and not change.resolved_order_ids:
    return "unchanged"
  key = skipped_orders_key(store_scope)

  for _ in range(max_attempts):
    read = await repository.skipped_orders_row(key)
    if read.error is not None:
      return "failed"
    row = read.rows[0] if read.rows else None

    current = parse_skipped_orders(row["value"]) if row else []
    merged = merge_skipped_orders(current, change, now_iso)
    if merged == current:
      return "unchanged"

    if row is None:
      inserted = await repository.insert_skipped_orders(key, user_id, merged)
      if inserted.error is None:
        return "written"
      if sqlstate(inserted.error) == _UNIQUE_VIOLATION:
        continue
      return "failed"

    # The version this round read. The column defaults to now() and the trigger sets it on every update, so a stored row always carries
    # one; without it there is nothing to compare against, so do not write blind.
    if row["updated_at"] is None:
      return "failed"
    written = await repository.replace_skipped_orders(key, merged, read_version=row["updated_at"])
    if written.error is not None:
      return "failed"
    if written.rows:
      return "written"
    # Zero rows: another run changed the row since this round read it.
  return "contended"


def skipped_orders_status(orders: Sequence[SkippedCurrencyOrder]) -> SkippedOrdersStatus:
  """The panel's slice of a stored list: exact count, oldest orders first."""
  return {"count": len(orders), "orders": list(orders[:SKIPPED_ORDERS_STATUS_LIMIT])}
