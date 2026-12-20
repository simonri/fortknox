"""The `underlag_left_on_replaced_copies(p_company_id)` RPC (db_objects python_service, module documents), read by the
migration workspace (src/extensions/general/arcim-migration/lib/replaced-copy-underlag.ts).

The RPC ran as its caller, so RLS hid another company's verifikat from a member. The three tables are read through
their CompanyScoped models, so the session's company scope does the same here, on top of the explicit company filter.
The SQL function's 8 s statement_timeout is kept for the read and put back after it; its plan_cache_mode only tuned the
function's cached plan.
"""

from uuid import UUID

from sqlalchemy import exists, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from api.models.bookkeeping import FiscalPeriod, JournalEntry
from api.models.documents import DocumentAttachment


async def underlag_left_on_replaced_copies(session: AsyncSession, company_id: UUID) -> int:
  """How many live verifikat have no underlag while the copy a re-run migration reversed, of the same source voucher in
  the same fiscal year, still holds one. Open years only: a closed or locked year refuses the link."""
  live, reversed_copy = aliased(JournalEntry), aliased(JournalEntry)
  own, left = aliased(DocumentAttachment), aliased(DocumentAttachment)
  has_own = exists().where(own.journal_entry_id == live.id, own.company_id == company_id, own.is_current_version.is_(True))
  left_on_the_copy = (
    select(reversed_copy.id)
    .join(left, (left.journal_entry_id == reversed_copy.id) & (left.company_id == company_id) & left.is_current_version.is_(True))
    .where(
      reversed_copy.company_id == company_id,
      reversed_copy.status == "reversed",
      reversed_copy.fiscal_period_id == live.fiscal_period_id,
      reversed_copy.source_voucher_series == live.source_voucher_series,
      reversed_copy.source_voucher_number == live.source_voucher_number,
    )
    .correlate(live)
    .exists()
  )
  query = (
    select(func.count(live.id))
    .join(FiscalPeriod, (FiscalPeriod.id == live.fiscal_period_id) & (FiscalPeriod.company_id == company_id))
    .where(
      live.company_id == company_id,
      live.status == "posted",
      live.source_voucher_series.is_not(None),
      live.source_voucher_number.is_not(None),
      FiscalPeriod.is_closed.is_(False),
      FiscalPeriod.locked_at.is_(None),
      ~has_own,
      left_on_the_copy,
    )
  )
  async with session.begin_nested():
    previous = await session.scalar(text("SELECT current_setting('statement_timeout')"))
    await session.execute(text("SELECT set_config('statement_timeout', '8s', true)"))
    count = await session.scalar(query)
    await session.execute(text("SELECT set_config('statement_timeout', :t, true)"), {"t": previous})
  return count or 0
