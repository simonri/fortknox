"""Port of src/lib/collections/settlement-reversal.ts: a reversed collections payout voucher returns the payout to be booked again."""

from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.collections_rows import failure_text, read_row, table_of, update_rows
from api.models.platform import CollectionCollectedPayment, CollectionSettlement, CollectionSettlementLine

_log = structlog.get_logger("collections/settlement-reversal")

_SETTLEMENTS = table_of(CollectionSettlement)
_LINES = table_of(CollectionSettlementLine)
_COLLECTED = table_of(CollectionCollectedPayment)

SETTLEMENT_VOUCHER_REVERSED = "voucher_reversed"
"""The reason a payout waits for a person again after its voucher was reversed."""


async def release_settlement_after_reversal(session: AsyncSession, company_id: Any, journal_entry_id: str) -> dict[str, bool]:
  """A payout voucher (source_type collection_settlement) reversed through the storno path: the payout goes back to the settlements
  view for a person to book again. The storno puts the collected capital back on the clearing account, so the collected payments the
  payout settled are untied from it, its lines are unbooked, and the booked mark is cleared so the next voucher is told to the
  provider. The archived settlement PDF stays the underlag of the reversed voucher; the next booking archives a fresh copy for its own
  voucher (a document is the underlag of one voucher).

  Like the other business-state mirrors after a reversal it never undoes the storno: a failure is logged and the payout keeps pointing
  at the reversed voucher until it is run again. Answers {released}."""
  company, entry = str(company_id), str(journal_entry_id)
  try:
    async with session.begin_nested():
      settlement = await read_row(
        session,
        "SELECT id FROM collection_settlements WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:e AS uuid)",
        c=company,
        e=entry,
      )
      if settlement is None:
        return {"released": False}
      settlement_id = settlement["id"]
      await update_rows(
        session, CollectionCollectedPayment, {"settlement_id": None}, _COLLECTED.c.company_id == company, _COLLECTED.c.settlement_id == settlement_id
      )
      await update_rows(session, CollectionSettlementLine, {"booked": False}, _LINES.c.company_id == company, _LINES.c.settlement_id == settlement_id)
      await update_rows(
        session,
        CollectionSettlement,
        {
          "status": "needs_mapping",
          "needs_mapping_reason": SETTLEMENT_VOUCHER_REVERSED,
          "journal_entry_id": None,
          "booked_at": None,
          "booked_by": None,
          "document_attachment_id": None,
          "provider_acknowledged_at": None,
          "booking_lease_until": None,
          # The storno released the bank row from the voucher; the next booking links it again.
          "bank_transaction_id": None,
        },
        _SETTLEMENTS.c.company_id == company,
        _SETTLEMENTS.c.id == settlement_id,
        _SETTLEMENTS.c.journal_entry_id == entry,
      )
  except Exception as error:
    _log.error("failed to release the payout of a reversed payout voucher", companyId=company, entryId=entry, error=failure_text(error))
    return {"released": False}
  _log.info("payout returned to the settlements view after its voucher was reversed", settlementId=settlement_id, entryId=entry)
  return {"released": True}
