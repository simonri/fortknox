"""The `check_sie_import_duplicate_vouchers` RPC (migration 20261116093917, db_objects python_service, module
bookkeeping): one page of companies of the weekly SIE import invariant check, which lib/import/sie-import-invariants.ts
walks to the last company.

It reads every company, as the service role did: only the cron may call it. A copy is two or more posted imported
verifikat of one company and fiscal year with the same source series, number and date; a reused source number on another
date is another verifikat. A copy that holds a verifikat with an import batch is one the import engine can still make
(the violation); a copy made only of verifikat from before batches is known history, reported apart.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_SAMPLES = 20

_PAGE = text("""
  SELECT c.id FROM public.companies c
  WHERE CAST(:after AS uuid) IS NULL OR c.id > CAST(:after AS uuid)
  ORDER BY c.id
  LIMIT greatest(coalesce(CAST(:limit AS integer), 500), 1)
""")

# Every company id between the page's first and last is in the page. The first grouping streams off
# idx_journal_entries_posted_import_source_voucher.
_COPIES = text("""
  WITH shared_numbers AS (
    SELECT company_id, fiscal_period_id, source_voucher_series, source_voucher_number
    FROM public.journal_entries
    WHERE source_type = 'import' AND status = 'posted'
      AND source_voucher_series IS NOT NULL AND source_voucher_number IS NOT NULL
      AND company_id BETWEEN :first AND :last
    GROUP BY company_id, fiscal_period_id, source_voucher_series, source_voucher_number HAVING count(*) > 1
  ), copies AS (
    SELECT j.company_id, j.fiscal_period_id, j.source_voucher_series, j.source_voucher_number, j.entry_date,
           count(*) AS n, bool_or(j.import_batch_id IS NOT NULL) AS batch_owned
    FROM shared_numbers s
    JOIN public.journal_entries j ON j.company_id = s.company_id AND j.fiscal_period_id = s.fiscal_period_id
      AND j.source_voucher_series = s.source_voucher_series AND j.source_voucher_number = s.source_voucher_number
    WHERE j.source_type = 'import' AND j.status = 'posted'
      AND j.source_voucher_series IS NOT NULL AND j.source_voucher_number IS NOT NULL
    GROUP BY j.company_id, j.fiscal_period_id, j.source_voucher_series, j.source_voucher_number, j.entry_date
    HAVING count(*) > 1
  )
  SELECT NOT EXISTS (SELECT 1 FROM public.companies WHERE id > :last) AS done,
         (SELECT count(*) FROM copies WHERE batch_owned) AS duplicate_groups,
         (SELECT coalesce(sum(n - 1), 0)::bigint FROM copies WHERE batch_owned) AS extra_vouchers,
         (SELECT coalesce(jsonb_agg(to_jsonb(d) ORDER BY d.company_id, d.fiscal_period_id, d.source_voucher_series,
                                    d.source_voucher_number, d.entry_date), '[]'::jsonb)
          FROM (SELECT company_id, fiscal_period_id, source_voucher_series, source_voucher_number, entry_date, n
                FROM copies WHERE batch_owned
                ORDER BY company_id, fiscal_period_id, source_voucher_series, source_voucher_number, entry_date
                LIMIT :samples) d) AS duplicate_samples,
         (SELECT count(*) FROM copies WHERE NOT batch_owned) AS legacy_duplicate_groups,
         (SELECT coalesce(sum(n - 1), 0)::bigint FROM copies WHERE NOT batch_owned) AS legacy_extra_vouchers
""")


async def check_sie_import_duplicate_vouchers(
  session: AsyncSession, after_company_id: UUID | str | None = None, company_limit: int | None = 500
) -> dict[str, Any]:
  """The duplicate check over the next `company_limit` companies in id order after `after_company_id`, within the RPC's
  own 30 s statement timeout."""
  async with session.begin_nested():
    previous = (await session.execute(text("SELECT current_setting('statement_timeout')"))).scalar_one()
    await session.execute(text("SELECT set_config('statement_timeout', '30s', true)"))
    page = await _check(session, after_company_id, company_limit)
    await session.execute(text("SELECT set_config('statement_timeout', :previous, true)"), {"previous": previous})
  return page


async def _check(session: AsyncSession, after_company_id: UUID | str | None, company_limit: int | None) -> dict[str, Any]:
  after = None if after_company_id is None else str(after_company_id)
  companies = (await session.execute(_PAGE, {"after": after, "limit": company_limit})).scalars().all()
  if not companies:
    return {
      "companies_checked": 0,
      "last_company_id": after,
      "done": True,
      "duplicate_groups": 0,
      "extra_vouchers": 0,
      "duplicate_samples": [],
      "legacy_duplicate_groups": 0,
      "legacy_extra_vouchers": 0,
    }
  found = (await session.execute(_COPIES, {"first": companies[0], "last": companies[-1], "samples": _SAMPLES})).mappings().one()
  return {"companies_checked": len(companies), "last_company_id": str(companies[-1]), **found}
