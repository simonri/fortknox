"""Orders the sync skipped because their currency could not be resolved (order_currency.py), kept durably per store until a
later sync imports them (src/extensions/general/woocommerce/lib/skipped-orders.ts).

Why durable: the sync cursor moves past a skipped order (holding it would stall the whole feed on data only the store can fix),
so the per-run toast and the log were the only trace of an affärshändelse that never reached the Orders page. Every one of them
has to reach the books (BFL), so the list stays visible in the settings panel until the order imports.

Storage: extension_data (extension_id 'woocommerce'), one row per store. Keyed by the store scope, not the connection id: a
reconnect after a revoked key is a new connection row, and the list must survive it.

Ported by webshops.api.03: what GET /status reads. The sync's half (the merge and its compare-and-swap write) comes with
webshops.api.04."""

from collections.abc import Sequence
from typing import Any

from api.woocommerce.types import SkippedCurrencyOrder, SkippedOrdersStatus

WOO_EXTENSION_ID = "woocommerce"
SKIPPED_ORDERS_STATUS_LIMIT = 50
"""How many entries GET /status hands the panel; the count is always exact."""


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


def skipped_orders_status(orders: Sequence[SkippedCurrencyOrder]) -> SkippedOrdersStatus:
  """The panel's slice of a stored list: exact count, oldest orders first."""
  return {"count": len(orders), "orders": list(orders[:SKIPPED_ORDERS_STATUS_LIMIT])}
