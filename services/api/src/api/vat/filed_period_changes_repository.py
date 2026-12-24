"""The ledger reads behind a change to a filed momsperiod: read only."""

from collections.abc import Sequence
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.bookkeeping import FiscalPeriod, JournalEntry, JournalEntryLine, JournalEntryRattelseLog
from api.models.integrations_core import ExtensionData

_ENTRY_COLUMNS = (
  JournalEntry.id,
  JournalEntry.voucher_series,
  JournalEntry.voucher_number,
  JournalEntry.entry_date,
  JournalEntry.source_type,
  JournalEntry.status,
  JournalEntry.committed_at,
  JournalEntry.created_at,
  JournalEntry.import_batch_id,
)

# Every filing's verifikat in one statement, where the TS read them a few filings at a time: `filing` is the filing's place
# in the lists. Every posted verifikat carries committed_at (set_committed_at stamps the commit).
_POSTED_AFTER = text("""
  SELECT f.filing, e.id, e.voucher_series, e.voucher_number, e.entry_date, e.source_type, e.status, e.committed_at, e.created_at,
         e.import_batch_id
    FROM unnest(CAST(:starts AS date[]), CAST(:ends AS date[]), CAST(:baselines AS timestamptz[]))
           WITH ORDINALITY AS f(period_start, period_end, baseline, filing)
    JOIN journal_entries e
      ON e.company_id = :company_id
     AND e.status IN ('posted', 'reversed')
     AND e.entry_date BETWEEN f.period_start AND f.period_end
     AND e.committed_at > f.baseline
   ORDER BY f.filing, e.id
""")


class FiledPeriodChangesRepository:
  def __init__(self, session: AsyncSession, company_id: UUID | str) -> None:
    self.session = session
    self.company_id = UUID(str(company_id))

  async def list_submission_states(self) -> Sequence[RowMapping]:
    """The Skatteverket connection's submission state per period (extension_data, extension skatteverket)."""
    statement = (
      select(ExtensionData.key, ExtensionData.value)
      .where(ExtensionData.company_id == self.company_id, ExtensionData.extension_id == "skatteverket", ExtensionData.key.like("submission_%"))
      .order_by(ExtensionData.id)
    )
    return (await self.session.execute(statement)).mappings().all()

  async def list_posted_after(self, filings: Sequence[tuple[date, date, datetime]]) -> Sequence[RowMapping]:
    """Per filing (period_start, period_end, baseline), the verifikat dated in the period and committed after the baseline;
    `filing` counts from 1."""
    params: dict[str, Any] = {
      "company_id": self.company_id,
      "starts": [start for start, _, _ in filings],
      "ends": [end for _, end, _ in filings],
      "baselines": [baseline for _, _, baseline in filings],
    }
    return (await self.session.execute(_POSTED_AFTER, params)).mappings().all()

  async def list_rattelser_after(self, after: datetime) -> Sequence[RowMapping]:
    log = JournalEntryRattelseLog
    statement = (
      select(log.id, log.journal_entry_id, log.rattelse_type, log.old_entry_date, log.new_entry_date, log.struck_lines, log.added_lines, log.created_at)
      .where(log.company_id == self.company_id, log.created_at > after)
      .order_by(log.id)
    )
    return (await self.session.execute(statement)).mappings().all()

  async def list_closing_entry_ids(self) -> Sequence[UUID | None]:
    statement = select(FiscalPeriod.closing_entry_id).where(FiscalPeriod.company_id == self.company_id, FiscalPeriod.closing_entry_id.is_not(None))
    return (await self.session.execute(statement)).scalars().all()

  async def list_entries(self, entry_ids: Sequence[UUID]) -> Sequence[RowMapping]:
    statement = select(*_ENTRY_COLUMNS).where(JournalEntry.company_id == self.company_id, JournalEntry.id.in_(entry_ids)).order_by(JournalEntry.id)
    return (await self.session.execute(statement)).mappings().all()

  async def list_lines(self, entry_ids: Sequence[UUID]) -> Sequence[RowMapping]:
    line = JournalEntryLine
    statement = (
      select(line.id, line.journal_entry_id, line.account_number, line.debit_amount, line.credit_amount)
      .join(JournalEntry, JournalEntry.id == line.journal_entry_id)
      .where(JournalEntry.company_id == self.company_id, line.journal_entry_id.in_(entry_ids))
      .order_by(line.id)
    )
    return (await self.session.execute(statement)).mappings().all()
