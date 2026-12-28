"""src/lib/invoices/credit-note-booked-ore.ts (ported early by invoicing.delta.03)."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.live_journal_entry import live_journal_entry
from api.invoices.credit_note_refund_plan import credit_note_booked_ore
from api.invoices.rounding import has_ore_to_round


async def read_credit_note_booked_ore(session: AsyncSession, company_id: Any, credit_note: Mapping[str, Any]) -> Decimal:
  """The öresavrundning a kreditfaktura's own verifikat booked (credit_note_booked_ore), read off the verifikat as the
  ledger holds it now: followed through a storno to its correction (live_journal_entry), struck lines gone after an inline
  rättelse. The refund door and its dialog ask here, so both pay back the same figure.

  Only a kronor credit note with öre in its total can have booked an öresavrundning; any other costs no read. A verifikat
  that is not live answers 0: the refund then pays back the credit note's own figure. Raises on a read error."""
  if not credit_note.get("journal_entry_id") or not has_ore_to_round(credit_note):
    return Decimal(0)
  company = UUID(str(company_id))
  async with session.begin_nested():
    live = await live_journal_entry(session, company, UUID(str(credit_note["journal_entry_id"])))
    if live.entry_id is None:
      return Decimal(0)
    lines = await session.execute(
      text("""
        SELECT l.account_number, l.debit_amount, l.credit_amount
          FROM journal_entry_lines l JOIN journal_entries je ON je.id = l.journal_entry_id
         WHERE je.id = :e AND je.company_id = :c AND je.status = 'posted'
      """),
      {"e": live.entry_id, "c": company},
    )
    return credit_note_booked_ore(credit_note["total"], [dict(line) for line in lines.mappings()])
