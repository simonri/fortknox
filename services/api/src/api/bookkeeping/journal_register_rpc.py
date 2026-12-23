"""The SQL reads of posted verifikat behind the grundbok and the reports' latest voucher numbers (migrations
20261023093940_ledger_report_pages and 20261023093910_latest_posted_vouchers; db_objects python_service, module
bookkeeping), read by lib/reports/journal-register.ts and lib/reports/latest-vouchers.ts."""

import json
from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_PAGE = text("""
  WITH page AS (
    SELECT e.id, coalesce(nullif(e.voucher_series, ''), 'A') AS series, e.voucher_number,
           e.entry_date, e.description, e.source_type, e.status
    FROM public.journal_entries e
    WHERE e.company_id = :c
      AND e.fiscal_period_id = :fp
      AND e.status IN ('posted', 'reversed')
      AND (CAST(:after_series AS text) IS NULL
           OR (coalesce(nullif(e.voucher_series, ''), 'A'), e.voucher_number, e.id)
              > (CAST(:after_series AS text), CAST(:after_number AS integer), CAST(:after_id AS uuid)))
    ORDER BY coalesce(nullif(e.voucher_series, ''), 'A'), e.voucher_number, e.id
    LIMIT least(greatest(coalesce(CAST(:limit AS integer), 200), 1), 2000)
  )
  SELECT p.id::text AS id, p.series AS voucher_series, p.voucher_number, p.entry_date::text AS entry_date, p.description,
         p.source_type, p.status,
         coalesce((
           SELECT jsonb_agg(jsonb_build_object(
                    'account_number', l.account_number,
                    'debit_amount', l.debit_amount::text,
                    'credit_amount', l.credit_amount::text)
                  ORDER BY l.account_number, l.id)
           FROM public.journal_entry_lines l
           WHERE l.journal_entry_id = p.id
         ), '[]'::jsonb)::text AS lines
  FROM page p
  ORDER BY p.series, p.voucher_number, p.id
""")

_COUNT = text("""
  SELECT count(*) FROM public.journal_entries e
  WHERE e.company_id = :c AND e.fiscal_period_id = :fp AND e.status IN ('posted', 'reversed')
""")

# ledger_account_days_ready(p_company_id): the day summaries are built for the company.
_READY = text("SELECT EXISTS (SELECT 1 FROM public.ledger_account_days_companies r WHERE r.company_id = :c)")

_SUMS_FROM_DAYS = text("""
  SELECT coalesce(sum(d.debit), 0) AS debit, coalesce(sum(d.credit), 0) AS credit
  FROM public.ledger_account_days d
  WHERE d.company_id = :c AND d.fiscal_period_id = :fp
""")

_SUMS_FROM_LINES = text("""
  SELECT coalesce(sum(coalesce(l.debit_amount, 0)), 0) AS debit, coalesce(sum(coalesce(l.credit_amount, 0)), 0) AS credit
  FROM public.journal_entries e
  JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
  WHERE e.company_id = :c AND e.fiscal_period_id = :fp AND e.status IN ('posted', 'reversed')
""")

# One index probe per series, then one per series for its highest number in the window.
_LATEST = text("""
  WITH RECURSIVE series AS (
    (
      SELECT e.voucher_series AS s
      FROM public.journal_entries e
      WHERE e.company_id = :c AND e.fiscal_period_id = :fp AND e.voucher_number > 0 AND e.voucher_series IS NOT NULL
      ORDER BY e.voucher_series
      LIMIT 1
    )
    UNION ALL
    SELECT (
      SELECT e.voucher_series
      FROM public.journal_entries e
      WHERE e.company_id = :c AND e.fiscal_period_id = :fp AND e.voucher_number > 0 AND e.voucher_series > series.s
      ORDER BY e.voucher_series
      LIMIT 1
    )
    FROM series
    WHERE series.s IS NOT NULL
  ),
  latest AS (
    SELECT series.s AS series_name, (
      SELECT e.voucher_number
      FROM public.journal_entries e
      WHERE e.company_id = :c AND e.fiscal_period_id = :fp AND e.voucher_series = series.s
        AND e.voucher_number > 0 AND e.status IN ('posted', 'reversed')
        AND (CAST(CAST(:to_date AS text) AS date) IS NULL OR e.entry_date <= CAST(CAST(:to_date AS text) AS date))
        AND (CAST(CAST(:from_date AS text) AS date) IS NULL OR e.entry_date >= CAST(CAST(:from_date AS text) AS date))
      ORDER BY e.voucher_number DESC
      LIMIT 1
    ) AS n
    FROM series
    WHERE series.s IS NOT NULL
    UNION ALL
    SELECT NULL, (
      SELECT e.voucher_number
      FROM public.journal_entries e
      WHERE e.company_id = :c AND e.fiscal_period_id = :fp AND e.voucher_series IS NULL
        AND e.voucher_number > 0 AND e.status IN ('posted', 'reversed')
        AND (CAST(CAST(:to_date AS text) AS date) IS NULL OR e.entry_date <= CAST(CAST(:to_date AS text) AS date))
        AND (CAST(CAST(:from_date AS text) AS date) IS NULL OR e.entry_date >= CAST(CAST(:from_date AS text) AS date))
      ORDER BY e.voucher_number DESC
      LIMIT 1
    )
  )
  SELECT coalesce(nullif(l.series_name, ''), 'A') AS voucher_series, max(l.n) AS last_number
  FROM latest l
  WHERE l.n IS NOT NULL
  GROUP BY 1
  ORDER BY 1
""")


def _decimal(value: str | None) -> Decimal | None:
  return None if value is None else Decimal(value)


async def get_journal_register_page(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: UUID | str,
  *,
  after: Mapping[str, Any] | None = None,
  limit: int | None = None,
) -> list[dict[str, Any]]:
  """get_journal_register_page: the year's posted and reversed verifikat in registration order (series, number) from
  `after` ({voucher_series, voucher_number, id}: the last one shown) on, each with its lines by account."""
  cursor = after or {}
  rows = (
    await session.execute(
      _PAGE,
      {
        "c": str(company_id),
        "fp": str(fiscal_period_id),
        "after_series": cursor.get("voucher_series"),
        "after_number": cursor.get("voucher_number"),
        "after_id": cursor.get("id"),
        "limit": limit,
      },
    )
  ).mappings()
  return [
    {
      **row,
      "lines": [
        {**line, "debit_amount": _decimal(line["debit_amount"]), "credit_amount": _decimal(line["credit_amount"])} for line in json.loads(row["lines"])
      ],
    }
    for row in rows
  ]


async def get_journal_register_totals(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str) -> dict[str, Any]:
  """get_journal_register_totals: the count and sums of every verifikat the register lists, from the day summaries once
  they are built for the company."""
  params = {"c": str(company_id), "fp": str(fiscal_period_id)}
  total_entries = (await session.execute(_COUNT, params)).scalar_one()
  ready = (await session.execute(_READY, {"c": str(company_id)})).scalar_one()
  sums = (await session.execute(_SUMS_FROM_DAYS if ready else _SUMS_FROM_LINES, params)).one()
  return {"total_entries": total_entries, "total_debit": sums.debit, "total_credit": sums.credit}


async def latest_posted_vouchers(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, from_date: str | None, to_date: str | None
) -> list[dict[str, Any]]:
  """latest_posted_vouchers: the highest number per series among the posted and reversed verifikat dated in the window.
  A verifikat without a series counts as A."""
  rows = await session.execute(_LATEST, {"c": str(company_id), "fp": str(fiscal_period_id), "from_date": from_date, "to_date": to_date})
  return [{"voucher_series": row.voucher_series, "last_number": row.last_number} for row in rows]
