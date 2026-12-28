"""The ledger summaries' build and compaction (ports of the RPCs build_ledger_account_days, compact_ledger_account_days,
ledger_account_days_pending and ledger_account_days_unfolded), run by the reports.ledger_account_days_build cron.

ledger_account_days and ledger_dimension_days hold the posted ledger's sums per account (and dimension tag) and day,
ledger_account_entries and ledger_dimension_entries where the lines are. The kept trigger function ledger_days_apply_lines keeps
them in step under the same advisory lock, shared: a build takes it alone, so the company's postings wait for it."""

from uuid import UUID

from sqlalchemy import CursorResult, text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db.statement_timeout import apply_rpc_statement_timeout
from api.reports.ledger_summary_settings import summary_settings

_SUMMARIES = ("ledger_account_days", "ledger_dimension_days", "ledger_account_entries", "ledger_dimension_entries")

_BUILD = text("""
  WITH lines AS MATERIALIZED (
    SELECT e.company_id, e.fiscal_period_id, e.entry_date, e.voucher_number, e.id AS journal_entry_id,
           l.account_number, l.debit_amount, l.credit_amount, l.dimensions
    FROM public.journal_entries e
    JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
    WHERE e.company_id = :c
      AND e.status IN ('posted', 'reversed')
  ),
  tags AS MATERIALIZED (
    SELECT x.*, d.key AS dim_no, d.value #>> '{}' AS code
    FROM lines x
    CROSS JOIN LATERAL jsonb_each(CASE WHEN jsonb_typeof(x.dimensions) = 'object' THEN x.dimensions ELSE CAST('{}' AS jsonb) END) d
    WHERE jsonb_typeof(d.value) = 'string'
  ),
  account_days AS (
    INSERT INTO public.ledger_account_days
      (company_id, fiscal_period_id, account_number, entry_date,
       debit, credit, net_debit, net_credit, line_count)
    SELECT x.company_id, x.fiscal_period_id, x.account_number, x.entry_date,
           sum(coalesce(x.debit_amount, 0)),
           sum(coalesce(x.credit_amount, 0)),
           sum(greatest(x.debit_amount - x.credit_amount, 0)),
           sum(greatest(x.credit_amount - x.debit_amount, 0)),
           CAST(count(*) AS integer)
    FROM lines x
    GROUP BY 1, 2, 3, 4
    RETURNING 1
  ),
  dimension_days AS (
    INSERT INTO public.ledger_dimension_days
      (company_id, fiscal_period_id, dim_no, code, account_number, entry_date,
       debit, credit, net_debit, net_credit, line_count)
    SELECT t.company_id, t.fiscal_period_id, t.dim_no, t.code, t.account_number, t.entry_date,
           sum(coalesce(t.debit_amount, 0)),
           sum(coalesce(t.credit_amount, 0)),
           sum(greatest(t.debit_amount - t.credit_amount, 0)),
           sum(greatest(t.credit_amount - t.debit_amount, 0)),
           CAST(count(*) AS integer)
    FROM tags t
    GROUP BY 1, 2, 3, 4, 5, 6
    RETURNING 1
  ),
  account_entries AS (
    INSERT INTO public.ledger_account_entries
      (company_id, fiscal_period_id, account_number, entry_date, voucher_number, journal_entry_id, line_count)
    SELECT x.company_id, x.fiscal_period_id, x.account_number, x.entry_date, x.voucher_number, x.journal_entry_id,
           CAST(count(*) AS integer)
    FROM lines x
    GROUP BY 1, 2, 3, 4, 5, 6
    RETURNING 1
  ),
  dimension_entries AS (
    INSERT INTO public.ledger_dimension_entries
      (company_id, fiscal_period_id, dim_no, code, account_number, entry_date, voucher_number, journal_entry_id, line_count)
    SELECT t.company_id, t.fiscal_period_id, t.dim_no, t.code, t.account_number, t.entry_date, t.voucher_number,
           t.journal_entry_id, CAST(count(*) AS integer)
    FROM tags t
    GROUP BY 1, 2, 3, 4, 5, 6, 7, 8
    RETURNING 1
  )
  SELECT CAST((SELECT count(*) FROM account_days) AS integer)
  FROM (SELECT count(*) FROM dimension_days) dd,
       (SELECT count(*) FROM account_entries) ae,
       (SELECT count(*) FROM dimension_entries) de
""")


def _fold(table: str, keys: str) -> str:
  """The slot rows writers left, added to the one row per key in slot 0."""
  return f"""
    WITH moved AS (
      DELETE FROM public.{table}
      WHERE company_id = :c AND slot <> 0
      RETURNING *
    )
    INSERT INTO public.{table} AS t
      ({keys}, debit, credit, net_debit, net_credit, line_count, slot)
    SELECT {keys}, sum(m.debit), sum(m.credit), sum(m.net_debit), sum(m.net_credit), CAST(sum(m.line_count) AS integer), 0
    FROM moved m
    GROUP BY {keys}
    ORDER BY {keys}
    ON CONFLICT ({keys}, slot) DO UPDATE
    SET debit      = t.debit + EXCLUDED.debit,
        credit     = t.credit + EXCLUDED.credit,
        net_debit  = t.net_debit + EXCLUDED.net_debit,
        net_credit = t.net_credit + EXCLUDED.net_credit,
        line_count = t.line_count + EXCLUDED.line_count
  """


_FOLD_ACCOUNT_DAYS = text(_fold("ledger_account_days", "company_id, fiscal_period_id, account_number, entry_date"))
_FOLD_DIMENSION_DAYS = text(_fold("ledger_dimension_days", "company_id, fiscal_period_id, dim_no, code, account_number, entry_date"))


async def build_ledger_account_days(session: AsyncSession, company_id: UUID) -> int:
  """Rebuild the company's summaries from its journal and mark it built; returns the account days written."""
  company = {"c": company_id}
  await apply_rpc_statement_timeout(session, "build_ledger_account_days")
  async with summary_settings(session, work_mem="256MB"):
    await session.execute(text("SELECT pg_advisory_xact_lock(public.ledger_account_days_lock_key(:c))"), company)
    for table in _SUMMARIES:
      await session.execute(text(f"DELETE FROM public.{table} WHERE company_id = :c"), company)
    rows: int = (await session.execute(_BUILD, company)).scalar_one()
    await session.execute(
      text("""
        INSERT INTO public.ledger_account_days_companies (company_id, built_at)
        VALUES (:c, now())
        ON CONFLICT (company_id) DO UPDATE SET built_at = EXCLUDED.built_at
      """),
      company,
    )
  return rows


async def compact_ledger_account_days(session: AsyncSession, company_id: UUID) -> int:
  """Fold the company's writer slots into slot 0; the sums stay the same. Returns the account days folded into."""
  company = {"c": company_id}
  async with summary_settings(session):
    await session.execute(text("SELECT pg_advisory_xact_lock_shared(public.ledger_account_days_lock_key(:c))"), company)
    folded = await session.execute(_FOLD_ACCOUNT_DAYS, company)
    assert isinstance(folded, CursorResult)
    await session.execute(_FOLD_DIMENSION_DAYS, company)
    # A key whose lines are all gone carries nothing (no line, zero sums).
    for table in ("ledger_account_days", "ledger_dimension_days"):
      await session.execute(text(f"DELETE FROM public.{table} WHERE company_id = :c AND slot = 0 AND line_count = 0"), company)
  return folded.rowcount


async def ledger_account_days_pending(session: AsyncSession, limit: int) -> list[tuple[UUID, int]]:
  """The companies the build has not reached yet, with how many verifikat each has: fewest first, at most `limit`."""
  rows = await session.execute(
    text("""
      SELECT p.id, p.n
      FROM (
        SELECT c.id, (SELECT count(*) FROM public.journal_entries e WHERE e.company_id = c.id) AS n
        FROM public.companies c
        WHERE NOT EXISTS (
          SELECT 1 FROM public.ledger_account_days_companies r WHERE r.company_id = c.id
        )
      ) p
      ORDER BY p.n, p.id
      LIMIT greatest(CAST(:limit AS integer), 0)
    """),
    {"limit": limit},
  )
  return [(row.id, row.n) for row in rows]


async def ledger_account_days_unfolded(session: AsyncSession, limit: int) -> list[UUID]:
  """The companies with rows outside slot 0, at most `limit`."""
  rows = await session.execute(
    text("""
      SELECT u.company_id
      FROM (
        SELECT a.company_id FROM public.ledger_account_days a WHERE a.slot <> 0
        UNION
        SELECT d.company_id FROM public.ledger_dimension_days d WHERE d.slot <> 0
      ) u
      ORDER BY u.company_id
      LIMIT greatest(CAST(:limit AS integer), 0)
    """),
    {"limit": limit},
  )
  return list(rows.scalars())
