"""The `link_business_events_to_draft(p_company_id, p_journal_entry_id, p_event_ids, p_role, p_event_mode)` helper
(Accounted migration 20261018210000; db_objects platform, python_service, ported early by platform.tests.12).

Links the posting port's business events to a draft verifikat a posting function wrote, before commit_journal_entry
draws its number. No ids: nothing. strict: a refused link raises (no number drawn). shadow or None: a refused link is
logged as a warning and the posting goes ahead. Called only by the Python ports of the posting functions
(bulk_book_transactions, match_batch_allocate, link_invoice_to_voucher, link_supplier_invoice_to_voucher,
create_expense_payout_batch, commit_opening_balance_replacement). business_event_entries_guard refuses an event or
entry of another company and an entry that is no longer a draft.
"""

from collections.abc import Iterable
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger(__name__)

_INSERT = text("""
  INSERT INTO business_event_entries (business_event_id, journal_entry_id, company_id, role)
  SELECT e, CAST(:entry AS uuid), CAST(:company AS uuid), :role FROM unnest(CAST(:ids AS uuid[])) AS e
""")


async def link_business_events_to_draft(
  session: AsyncSession,
  company_id: UUID | str,
  journal_entry_id: UUID | str,
  event_ids: Iterable[UUID | str | None] | None,
  role: str,
  event_mode: str | None,
) -> int:
  """The number of links written."""
  ids = sorted({str(e) for e in event_ids or () if e is not None})
  if not ids:
    return 0
  params = {"ids": ids, "entry": str(journal_entry_id), "company": str(company_id), "role": role}

  if event_mode == "strict":
    return (await session.execute(_INSERT, params)).rowcount  # type: ignore[attr-defined]

  try:
    async with session.begin_nested():
      return (await session.execute(_INSERT, params)).rowcount  # type: ignore[attr-defined]
  except DBAPIError as e:
    cause = e.orig.__cause__ if e.orig is not None else None
    log.warning(
      "business event link not written (shadow); the posting goes ahead without it",
      journal_entry_id=str(journal_entry_id),
      company_id=str(company_id),
      error=str(cause or e.orig or e),
      sqlstate=getattr(cause, "sqlstate", None),
    )
    return 0
