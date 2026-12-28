"""The set-off side of a storno of a kvittning voucher (port of src/lib/invoices/counterparty-setoff/reversal.ts).

reverse_entry() is the sanctioned way back from a set-off booked by mistake. Before it posts the storno it asks
assert_counterparty_setoff_reversible() whether the two invoices can take the amount back (neither credited nor written off since);
after, it calls sync_counterparty_setoff_after_reversal(), which has api.parties.setoff_rpc.reverse_counterparty_setoff restore both
invoices, remove the two payment rows and mark the set-off reversed, in one savepoint.

Kept free of engine imports at module level so the engine can reach it through the composition seam without a cycle.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.collections_rows import Row, failure_text, read_row
from api.invoices.counterparty_setoff_errors import SetoffReversalRefusedError

log = structlog.get_logger("counterparty-setoff/reversal")

_BLOCKING_INVOICE_STATUSES = frozenset({"written_off", "credited", "cancelled", "draft"})
_BLOCKING_SUPPLIER_INVOICE_STATUSES = frozenset({"credited", "reversed"})


async def _live_setoff_for_voucher(session: AsyncSession, company_id: Any, journal_entry_id: str) -> Row | None:
  """The booked set-off of the voucher with both invoices' status now; None for a voucher with no live set-off."""
  return await read_row(
    session,
    """
    SELECT s.id, i.status AS invoice_status, si.status AS supplier_status FROM counterparty_setoffs s
      LEFT JOIN invoices i ON i.id = s.invoice_id AND i.company_id = s.company_id
      LEFT JOIN supplier_invoices si ON si.id = s.supplier_invoice_id AND si.company_id = s.company_id
     WHERE s.company_id = CAST(:c AS uuid) AND s.journal_entry_id = CAST(:e AS uuid) AND s.status = 'booked'
    """,
    c=str(company_id),
    e=str(journal_entry_id),
  )


async def assert_counterparty_setoff_reversible(session: AsyncSession, company_id: Any, journal_entry_id: str) -> None:
  """Raises SetoffReversalRefusedError when an invoice of the set-off has been credited or written off since."""
  setoff = await _live_setoff_for_voucher(session, company_id, journal_entry_id)
  # A voucher with no live set-off (its row was never written) reverses freely.
  if setoff is None:
    return
  if (
    not setoff["invoice_status"]
    or not setoff["supplier_status"]
    or setoff["invoice_status"] in _BLOCKING_INVOICE_STATUSES
    or setoff["supplier_status"] in _BLOCKING_SUPPLIER_INVOICE_STATUSES
  ):
    raise SetoffReversalRefusedError


async def sync_counterparty_setoff_after_reversal(
  session: AsyncSession, company_id: Any, user_id: Any, journal_entry_id: str, storno: Mapping[str, Any]
) -> None:
  """Restores both invoices once the storno {id} is posted, and never raises."""
  from api.parties import setoff_rpc

  try:
    async with session.begin_nested():
      setoff = await _live_setoff_for_voucher(session, company_id, journal_entry_id)
      if setoff is None:
        return
      result = await setoff_rpc.reverse_counterparty_setoff(
        session, UUID(str(company_id)), UUID(setoff["id"]), UUID(str(storno["id"])), UUID(str(user_id)) if user_id else None
      )
      if not result["ok"]:
        raise RuntimeError(f"reverse_counterparty_setoff refused: {result['code']}")
  except Exception as error:
    # The storno stands (BFL); both invoices and their payment rows now disagree with it until an operator runs the reversal again.
    log.exception(
      "counterparty set-off not restored after a storno",
      error=failure_text(error),
      companyId=str(company_id),
      originalEntryId=str(journal_entry_id),
      stornoEntryId=str(storno["id"]),
    )
