"""The tag set summary's build and compaction (ports of the RPCs build_ledger_tagset_days, compact_ledger_tagset_days,
ledger_tagset_days_ready, _pending and _unfolded), run by the reports.ledger_account_days_build cron. ledger_tagset_days holds
the posted ledger's sums per account, day and the line's whole tag set, for the result across two dimensions."""

from uuid import UUID

from sqlalchemy import CursorResult, text
from sqlalchemy.ext.asyncio import AsyncSession

from api.reports.ledger_summary_settings import summary_settings

_INSERT = """
  INSERT INTO public.ledger_tagset_days
    (company_id, fiscal_period_id, account_number, entry_date, tags, debit, credit, line_count)
  SELECT e.company_id, e.fiscal_period_id, l.account_number, e.entry_date, t.tags,
         sum(coalesce(l.debit_amount, 0)), sum(coalesce(l.credit_amount, 0)), CAST(count(*) AS integer)
  FROM {tagged}public.journal_entries e{tagged_on}
  JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
  CROSS JOIN LATERAL (SELECT public.ledger_line_tags(l.dimensions) AS tags) t
  WHERE e.company_id = :c
    AND e.status IN ('posted', 'reversed')
    AND t.tags IS NOT NULL
  GROUP BY 1, 2, 3, 4, 5
"""
_TAGGED = "(SELECT DISTINCT d.journal_entry_id FROM public.ledger_dimension_entries d WHERE d.company_id = :c) x JOIN "
# A company whose summaries are built has its tagged verifikat listed: only those are read.
_FROM_TAGGED_ENTRIES = text(_INSERT.format(tagged=_TAGGED, tagged_on=" ON e.id = x.journal_entry_id"))
_FROM_EVERY_ENTRY = text(_INSERT.format(tagged="", tagged_on=""))

_FOLD = text("""
  WITH moved AS (
    DELETE FROM public.ledger_tagset_days
    WHERE company_id = :c AND slot <> 0
    RETURNING *
  )
  INSERT INTO public.ledger_tagset_days AS t
    (company_id, fiscal_period_id, account_number, entry_date, tags, debit, credit, line_count, slot)
  SELECT m.company_id, m.fiscal_period_id, m.account_number, m.entry_date, m.tags,
         sum(m.debit), sum(m.credit), CAST(sum(m.line_count) AS integer), 0
  FROM moved m
  GROUP BY 1, 2, 3, 4, 5
  ORDER BY 1, 2, 3, 4, 5
  ON CONFLICT (company_id, fiscal_period_id, account_number, entry_date, tags, slot) DO UPDATE
  SET debit      = t.debit + EXCLUDED.debit,
      credit     = t.credit + EXCLUDED.credit,
      line_count = t.line_count + EXCLUDED.line_count
""")


def _written(result: object) -> int:
  assert isinstance(result, CursorResult)
  return result.rowcount


async def build_ledger_tagset_days(session: AsyncSession, company_id: UUID) -> int:
  """Rebuild the company's ledger_tagset_days from its journal and list it in ledger_tagset_days_companies."""
  company = {"c": company_id}
  async with summary_settings(session, work_mem="256MB"):
    await session.execute(text("SELECT pg_advisory_xact_lock(public.ledger_account_days_lock_key(:c))"), company)
    await session.execute(text("DELETE FROM public.ledger_tagset_days WHERE company_id = :c"), company)
    built = text("SELECT EXISTS (SELECT 1 FROM public.ledger_account_days_companies r WHERE r.company_id = :c)")
    indexed = (await session.execute(built, company)).scalar_one()
    rows = _written(await session.execute(_FROM_TAGGED_ENTRIES if indexed else _FROM_EVERY_ENTRY, company))
    await session.execute(
      text("""
        INSERT INTO public.ledger_tagset_days_companies (company_id, built_at)
        VALUES (:c, now())
        ON CONFLICT (company_id) DO UPDATE SET built_at = EXCLUDED.built_at
      """),
      company,
    )
  return rows


async def compact_ledger_tagset_days(session: AsyncSession, company_id: UUID) -> int:
  """Fold the company's writer slots into slot 0; the sums stay the same."""
  company = {"c": company_id}
  async with summary_settings(session):
    await session.execute(text("SELECT pg_advisory_xact_lock_shared(public.ledger_account_days_lock_key(:c))"), company)
    rows = _written(await session.execute(_FOLD, company))
    await session.execute(text("DELETE FROM public.ledger_tagset_days WHERE company_id = :c AND slot = 0 AND line_count = 0"), company)
  return rows


async def ledger_tagset_days_ready(session: AsyncSession, company_id: UUID) -> bool:
  """Whether the company is listed in ledger_tagset_days_companies (its rows are complete)."""
  ready = text("SELECT EXISTS (SELECT 1 FROM public.ledger_tagset_days_companies r WHERE r.company_id = :c)")
  return bool((await session.execute(ready, {"c": company_id})).scalar_one())


async def ledger_tagset_days_pending(session: AsyncSession, limit: int) -> list[UUID]:
  """Companies whose summaries are built and whose tag sets are not, at most `limit`."""
  rows = await session.execute(
    text("""
      SELECT r.company_id
      FROM public.ledger_account_days_companies r
      WHERE NOT EXISTS (
        SELECT 1 FROM public.ledger_tagset_days_companies t WHERE t.company_id = r.company_id
      )
      ORDER BY r.company_id
      LIMIT greatest(CAST(:limit AS integer), 0)
    """),
    {"limit": limit},
  )
  return list(rows.scalars())


async def ledger_tagset_days_unfolded(session: AsyncSession, limit: int) -> list[UUID]:
  """Companies with rows outside slot 0, for the compaction, at most `limit`."""
  rows = await session.execute(
    text("""
      SELECT DISTINCT t.company_id
      FROM public.ledger_tagset_days t
      WHERE t.slot <> 0
      ORDER BY t.company_id
      LIMIT greatest(CAST(:limit AS integer), 0)
    """),
    {"limit": limit},
  )
  return list(rows.scalars())
