"""The registration verifikat booked from a supplier invoice that still stands, when there is one: port of
src/lib/supplier-invoices/standing-registration.ts (ported early by purchasing.delta.02).

A storno of the registration clears the invoice's pointer to it, so the invoice reads not booked. If that storno is
then deleted with Radera senaste verifikat, the original registration is posted again while the invoice still names
none, and Bokför would post the registration a second time. The Bokför step asks here first. A registration corrected
with storno + rättelse is reversed, and what stands for it is the posted correction at the end of its chain.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.correction_chain import live_entry_of


async def find_standing_registration(session: AsyncSession, company_id: UUID | str, supplier_invoice_id: str) -> str | None:
  """The newest posted registration verifikat booked from the invoice, else the posted correction of one, else None.
  Raises when a read fails or a correction chain is too long to follow."""
  rows = (
    await session.execute(
      text("""
        SELECT id, status FROM journal_entries
         WHERE company_id = CAST(:c AS uuid) AND source_type = 'supplier_invoice_registered' AND source_id = CAST(:id AS uuid)
           AND status IN ('posted', 'reversed')
         ORDER BY status = 'posted' DESC, committed_at DESC
      """),
      {"c": str(company_id), "id": supplier_invoice_id},
    )
  ).all()
  for entry_id, status in rows:
    if status == "posted":
      return str(entry_id)
    live = await live_entry_of(session, company_id, str(entry_id))
    if live.exhausted:
      raise RuntimeError("supplier invoice registration: correction chain too long to follow")
    if live.id is not None:
      return live.id
  return None
