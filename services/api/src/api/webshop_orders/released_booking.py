"""The reads behind is_webshop_booking_released (src/lib/webshop-orders/released-booking.ts, ported early by
webshops.api.01): which of the verifikat orders name a plain storno has released them from. Each raises when a read fails;
a caller that guessed would show a booked order as open work, or the reverse."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.common.db_error import db_error
from api.webshop_orders.booking_status import is_webshop_booking_released


@dataclass(frozen=True, slots=True)
class ReleasedWebshopBooking:
  """A verifikat that released the orders naming it, with where they book again: the series and fiscal year of the
  reversed verifikat, which its storno shares. Booking the order again there numbers the new verifikat after the storno, so
  the storno is never the last voucher Radera senaste verifikat may delete while the new booking stands."""

  id: str
  voucher_series: str
  fiscal_period_id: str


async def _read(session: AsyncSession, sql: str, params: Mapping[str, Any], context: str) -> list[dict[str, Any]]:
  result = await attempt(session, sql, params)
  if result.error is not None:
    raise db_error(result.error, context)
  return result.rows


async def _without_rattelse(session: AsyncSession, company_id: UUID | str, entries: Sequence[Mapping[str, Any]]) -> dict[str, ReleasedWebshopBooking]:
  """The reversed entries no rättelse replaced, by id."""
  reversed_entries = [entry for entry in entries if entry["status"] == "reversed"]
  corrected: set[str] = set()
  if reversed_entries:
    rows = await _read(
      session,
      """SELECT correction_of_id FROM journal_entries
          WHERE company_id = CAST(:c AS uuid) AND correction_of_id = ANY(CAST(:ids AS uuid[])) AND status <> 'cancelled'""",
      {"c": str(company_id), "ids": [str(entry["id"]) for entry in reversed_entries]},
      "webshop order booking: rättelse lookup",
    )
    corrected = {str(r["correction_of_id"]) for r in rows}
  return {
    str(entry["id"]): ReleasedWebshopBooking(
      id=str(entry["id"]), voucher_series=entry["voucher_series"] or "A", fiscal_period_id=str(entry["fiscal_period_id"])
    )
    for entry in reversed_entries
    if is_webshop_booking_released(entry, str(entry["id"]) in corrected)
  }


async def read_released_webshop_bookings(
  session: AsyncSession, company_id: UUID | str, entry_ids: Iterable[UUID | str | None]
) -> dict[str, ReleasedWebshopBooking]:
  """readReleasedWebshopBookings: the verifikat among `entry_ids` that released the orders naming them, by id."""
  ids = list(dict.fromkeys(str(i) for i in entry_ids if i))
  if not ids:
    return {}
  entries = await _read(
    session,
    "SELECT id, status, voucher_series, fiscal_period_id FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
    {"c": str(company_id), "ids": ids},
    "webshop order booking: verifikat lookup",
  )
  return await _without_rattelse(session, company_id, entries)


async def read_company_released_webshop_bookings(session: AsyncSession, company_id: UUID | str) -> dict[str, ReleasedWebshopBooking]:
  """readCompanyReleasedWebshopBookings: every verifikat of the company that released an order still naming it, the orders
  waiting to be booked again. Read from the company's reversed webshop verifikat, a short list, never from its orders."""
  reversed_entries = await _read(
    session,
    """SELECT id, status, voucher_series, fiscal_period_id FROM journal_entries
        WHERE company_id = CAST(:c AS uuid) AND source_type = 'webshop_order' AND status = 'reversed' ORDER BY id""",
    {"c": str(company_id)},
    "webshop order booking: reversed verifikat",
  )
  released = await _without_rattelse(session, company_id, reversed_entries)
  if not released:
    return released
  # An order booked again names its new verifikat: the one it left is no longer anybody's, and stays out of the filters.
  rows = await _read(
    session,
    "SELECT DISTINCT journal_entry_id FROM webshop_orders WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[]))",
    {"c": str(company_id), "ids": list(released)},
    "webshop order booking: orders naming a reversed verifikat",
  )
  named = {str(r["journal_entry_id"]) for r in rows}
  return {entry_id: booking for entry_id, booking in released.items() if entry_id in named}
