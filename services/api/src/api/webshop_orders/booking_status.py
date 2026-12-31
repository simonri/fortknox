"""Where a webshop order row stands: booked, marked, voided, invoiced, or to book (src/lib/webshop-orders/booking-status.ts,
ported early by webshops.api.01). Pure; `order` is a webshop_orders row."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal

type WebshopOrderBookingStatus = Literal["booked", "marked_booked", "voided", "invoiced", "in_transactions", "cancelled", "unpaid", "to_book"]

# The row status of an order the store cancelled. WooCommerce sends it as its own order status; the Shopify sync writes it
# when the order carries a cancelledAt.
WEBSHOP_ORDER_CANCELLED_STATUS = "cancelled"


def is_cancelled_in_store(order: Mapping[str, Any]) -> bool:
  """isCancelledInStore: whether the store reports the order cancelled. Refund rows never are."""
  return order["row_type"] == "order" and order["status"] == WEBSHOP_ORDER_CANCELLED_STATUS


def is_cancelled_without_refund(order: Mapping[str, Any]) -> bool:
  """isCancelledWithoutRefund: a cancelled order the store refunded nothing on. Nothing shows that money moved, so it may
  be voided (makulerad) instead of booked, and a machine never books it as a sale. Once the store has refunded money, the
  payment and the refund are affärshändelser that are booked (BFL 5 kap 1 §): the order books, with its refund rows, like
  any other."""
  return is_cancelled_in_store(order) and Decimal(str(order["refunded_total"])) == 0


def is_voidable(order: Mapping[str, Any]) -> bool:
  """isVoidable: an order the store cancelled without a refund, still open (not booked, invoiced or marked). An order that
  names a verifikat is not, even one a storno released (is_webshop_booking_released): deleting the storno posts that
  verifikat again."""
  return is_cancelled_without_refund(order) and order["journal_entry_id"] is None and order["invoice_id"] is None and order["manually_booked_at"] is None


def is_void_outdated(order: Mapping[str, Any]) -> bool:
  """isVoidOutdated: the row is voided, but the store has since reopened the order or refunded money on it. It stays closed
  until a person undoes the void; the Orders page flags it so they do."""
  return order["manually_booked_at"] is not None and order["manually_voided"] is True and not is_cancelled_without_refund(order)


def is_webshop_booking_released(entry: Mapping[str, Any] | None, has_rattelse: bool) -> bool:
  """isWebshopBookingReleased: whether the verifikat an order names (webshop_orders.journal_entry_id) has released it.

  A plain storno reverses the verifikat and leaves the pointer where it is: the order reads not booked, and booking it
  again moves the pointer to the new verifikat, which the freeze trigger allows once the old one is no longer posted.
  Deleting that storno with Radera senaste verifikat posts the verifikat again, and the order reads booked by itself. The
  pointer is the only record of which orders a day verifikat books, so it is never cleared.

  A rättelse reverses the verifikat too, but books its correction in its place (correction_of_id): that order stays
  booked. A draft or cancelled verifikat is a booking in flight, which its own claim cleans up: booked here too."""
  return entry is not None and entry["status"] == "reversed" and not has_rattelse


def webshop_order_booking_status(order: Mapping[str, Any], *, released: bool = False) -> WebshopOrderBookingStatus:
  """webshopOrderBookingStatus, in the order the Orders page decides its status chip. `released` is
  is_webshop_booking_released for the verifikat the order names: it reads as if it had never been booked."""
  if order["journal_entry_id"] and not released:
    return "booked"
  if order["manually_booked_at"]:
    return "voided" if order["manually_voided"] else "marked_booked"
  if order["invoice_id"]:
    return "invoiced"
  if order["legacy_transaction_id"]:
    return "in_transactions"
  if is_cancelled_in_store(order):
    return "cancelled"
  if not order["is_paid"] and order["row_type"] == "order":
    return "unpaid"
  return "to_book"


def where_webshop_order_booked(booked: Literal["booked", "unbooked"], released_entry_ids: Sequence[str]) -> tuple[str, dict[str, Any]]:
  """whereWebshopOrderBooked: the lists' booked and unbooked split as a SQL condition on webshop_orders with its
  parameters. Booked is every exit that books: an order that names a verifikat that stands, or one marked as booked outside
  the integration, never a voided row. Unbooked is the open set: no verifikat, or one that released the order
  (`released_entry_ids`, from read_company_released_webshop_bookings), and no mark, a void included."""
  names_released = "journal_entry_id = ANY(CAST(:released_entry_ids AS uuid[]))"
  params: dict[str, Any] = {"released_entry_ids": [str(i) for i in released_entry_ids]} if released_entry_ids else {}
  if booked == "booked":
    standing = f"journal_entry_id IS NOT NULL AND NOT {names_released}" if released_entry_ids else "journal_entry_id IS NOT NULL"
    return f"(({standing}) OR (manually_booked_at IS NOT NULL AND manually_voided IS FALSE))", params
  still_open = f"(journal_entry_id IS NULL OR {names_released})" if released_entry_ids else "journal_entry_id IS NULL"
  return f"({still_open} AND manually_booked_at IS NULL)", params
