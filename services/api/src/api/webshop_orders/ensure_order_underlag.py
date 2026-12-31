"""The retry of a booked order's orderunderlag (port of src/lib/webshop-orders/ensure-order-underlag.ts, ported early by
webshops.api.06).

Booking archives the underlag right after commit but never fails on it, so a verifikat can end up without one. This looks for the
system-generated orderunderlag on the order's verifikat and archives one only when it is missing, so repeating the call never files
a second copy. It adds a document and touches nothing else on the posted entry.
"""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.logging import Logger
from api.webshop_orders import order_underlag
from api.webshop_orders.book_order import load_webshop_order


@dataclass(frozen=True, slots=True)
class OrderUnderlagEnsured:
  """The verifikat carries its orderunderlag: found (already_attached) or archived now."""

  journal_entry_id: str
  document_id: str
  already_attached: bool


@dataclass(frozen=True, slots=True)
class OrderUnderlagRefused:
  kind: Literal["not_found", "not_booked", "failed"]
  """not_booked: no verifikat to attach to. failed: the lookup or the archive failed; nothing was attached."""
  journal_entry_id: str | None = None


async def ensure_webshop_order_underlag(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, order_id: str, log: Logger
) -> OrderUnderlagEnsured | OrderUnderlagRefused:
  order = await load_webshop_order(session, company_id, order_id)
  if order is None:
    return OrderUnderlagRefused("not_found")
  if not order["journal_entry_id"]:
    return OrderUnderlagRefused("not_booked")
  journal_entry_id = str(order["journal_entry_id"])

  existing = await attempt(
    session,
    """SELECT id FROM document_attachments
        WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:e AS uuid) AND upload_source = 'system'
          AND is_current_version AND file_name ILIKE :name LIMIT 1""",
    {"c": str(company_id), "e": journal_entry_id, "name": f"{order_underlag.ORDER_UNDERLAG_FILENAME_PREFIX}%"},
  )
  if existing.error is not None:
    # Fail closed: archiving on a broken lookup could file a duplicate.
    log.error("order underlag lookup failed", error=db_message(existing.error), orderId=order_id, journalEntryId=journal_entry_id)
    return OrderUnderlagRefused("failed", journal_entry_id)
  if existing.first is not None:
    return OrderUnderlagEnsured(journal_entry_id, str(existing.first["id"]), already_attached=True)

  archived = await order_underlag.archive_webshop_order_underlag(
    session, company_id=company_id, user_id=user_id, order=order, journal_entry_id=journal_entry_id, log=log
  )
  if not archived.ok or not archived.document_id:
    return OrderUnderlagRefused("failed", journal_entry_id)
  return OrderUnderlagEnsured(journal_entry_id, archived.document_id, already_attached=False)
