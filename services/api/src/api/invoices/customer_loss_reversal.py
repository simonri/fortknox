"""The decision-side mirror of a storno of a kundförlust voucher (port of src/lib/customer-loss/reversal.ts).

reverse_entry() is the sanctioned way back from a kundförlust decision booked by mistake. Before it posts the storno it asks
assert_customer_loss_reversible() whether the voucher is the invoice's latest live decision (a konstaterad write-off with a recovery after
it is undone recovery first); after, sync_customer_loss_after_reversal() records the annulment, which gives a written-off invoice its open
status back and makes the momsdeklaration add the ruta 05 base back in the storno's period.

Kept free of engine imports so the engine can import it without a cycle (the services import the engine).
"""

from collections.abc import Mapping
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.collections_rows import Row, failure_text, read_row
from api.invoices.customer_loss_amounts import live_rows
from api.invoices.customer_loss_errors import CustomerLossReversalRefusedError
from api.invoices.customer_loss_state import load_write_off_rows
from api.invoices.customer_loss_write_off import decision_id, record_write_off_for

log = structlog.get_logger("customer-loss/reversal")


async def _decision_for_voucher(session: AsyncSession, company_id: Any, journal_entry_id: str) -> tuple[Row, list[Row]] | None:
  found = await read_row(
    session,
    """
    SELECT invoice_id FROM invoice_write_offs
     WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:e AS uuid) AND kind <> 'annulled'
    """,
    c=str(company_id),
    e=str(journal_entry_id),
  )
  if found is None:
    return None
  rows = await load_write_off_rows(session, company_id, found["invoice_id"])
  row = next((r for r in rows if r["journal_entry_id"] == str(journal_entry_id) and r["kind"] != "annulled"), None)
  return (row, rows) if row is not None else None


async def assert_customer_loss_reversible(session: AsyncSession, company_id: Any, journal_entry_id: str) -> None:
  """Raises CustomerLossReversalRefusedError when a later live decision stands on the invoice."""
  found = await _decision_for_voucher(session, company_id, journal_entry_id)
  # A voucher with no decision (its row was never recorded) reverses freely.
  if found is None:
    return
  row, rows = found
  if any(r["id"] != row["id"] and r["decided_at"] > row["decided_at"] for r in live_rows(rows)):
    raise CustomerLossReversalRefusedError


async def sync_customer_loss_after_reversal(session: AsyncSession, company_id: Any, user_id: Any, journal_entry_id: str, storno: Mapping[str, Any]) -> None:
  """Records the annulment on the storno {id, entry_date}, and never raises."""
  try:
    async with session.begin_nested():
      found = await _decision_for_voucher(session, company_id, journal_entry_id)
      if found is None:
        return
      row, rows = found
      await record_write_off_for(
        session,
        company_id,
        user_id,
        write_off_id=decision_id(row["invoice_id"], "annulled", sum(1 for r in rows if r["kind"] == "annulled")),
        invoice_id=row["invoice_id"],
        kind="annulled",
        entry_date=storno["entry_date"],
        amount=row["amount"],
        net_amount=row["net_amount"],
        vat_amount=row["vat_amount"],
        vat_by_rate=row["vat_by_rate"],
        reserve_released=row["reserve_released"],
        journal_entry_id=storno["id"],
        evidence_document_id=None,
        reason="Verifikationen återförd (storno)",
        case_id=None,
        reverses_id=row["id"],
      )
  except Exception as error:
    # The storno stands (BFL); the decision row and the invoice status now disagree with it until an operator records the annulment.
    log.exception(
      "customer loss annulment not recorded after a storno",
      error=failure_text(error),
      companyId=str(company_id),
      originalEntryId=str(journal_entry_id),
      stornoEntryId=str(storno["id"]),
    )
