"""The verifikat list's period query as a service (db_objects python_service `list_fiscal_period_entries_with_related`,
latest body migration 20260927201017; ported by bookkeeping.api.02).

One page of the list for a fiscal period: entries of the period, plus (include_related) follow-up entries booked in a
later period whose source invoice or supplier invoice is dated inside it; cancelled hidden unless asked for; the
voucher-series filter applied before the total count (#798); drafts excluded on request unless a status is given; a
correction group collapsed to its live correction (a pure storno stays visible, #3149); same-date vouchers tiebroken
in the date-sort direction. The SQL is the function's own body (SECURITY INVOKER: it ran with the caller's rights),
run as a statement in the caller's transaction.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_ORDER = """
  CASE WHEN :sort_date = 'asc'  THEN {p}entry_date END ASC  NULLS LAST,
  CASE WHEN :sort_date = 'desc' THEN {p}entry_date END DESC NULLS LAST,
  CASE WHEN :sort_date = 'asc'  THEN {p}voucher_series END ASC,
  CASE WHEN :sort_date = 'desc' THEN {p}voucher_series END DESC,
  CASE WHEN :sort_date = 'asc'  THEN {p}voucher_number END ASC,
  CASE WHEN :sort_date = 'desc' THEN {p}voucher_number END DESC
"""

_LIST = text(f"""
  WITH period AS (
    SELECT period_start, period_end FROM public.fiscal_periods WHERE id = :period_id AND company_id = :company_id
  ),
  matching AS (
    SELECT je.*
    FROM public.journal_entries je
    CROSS JOIN period p
    WHERE je.company_id = :company_id
      AND (
        je.fiscal_period_id = :period_id
        OR (
          :include_related
          AND je.source_type IN ('invoice_paid','invoice_cash_payment','credit_note')
          AND EXISTS (
            SELECT 1 FROM public.invoices i
            WHERE i.id = je.source_id AND i.company_id = :company_id AND i.invoice_date BETWEEN p.period_start AND p.period_end
          )
        )
        OR (
          :include_related
          AND je.source_type IN ('supplier_invoice_paid','supplier_invoice_cash_payment','supplier_credit_note')
          AND EXISTS (
            SELECT 1 FROM public.supplier_invoices si
            WHERE si.id = je.source_id AND si.company_id = :company_id AND si.invoice_date BETWEEN p.period_start AND p.period_end
          )
        )
      )
      AND (CAST(:status AS text) IS NULL OR je.status = :status)
      AND (je.status <> 'cancelled' OR :status = 'cancelled')
      AND (CAST(:series AS text) IS NULL OR je.voucher_series = :series)
      AND (NOT :exclude_draft OR CAST(:status AS text) IS NOT NULL OR je.status <> 'draft')
      AND (
        NOT :collapse_corrections
        OR NOT EXISTS (
          SELECT 1 FROM public.journal_entries c
          WHERE c.company_id = :company_id
            AND c.source_type = 'correction'
            AND c.status = 'posted'
            AND c.correction_of_id = CASE WHEN je.source_type = 'storno' THEN je.reverses_id ELSE je.id END
        )
      )
      AND (CAST(CAST(:date_from AS text) AS date) IS NULL OR je.entry_date >= CAST(CAST(:date_from AS text) AS date))
      AND (CAST(CAST(:date_to AS text) AS date) IS NULL OR je.entry_date <= CAST(CAST(:date_to AS text) AS date))
  ),
  matching_with_total AS (
    SELECT m.*, COUNT(*) OVER () AS total FROM matching m
  ),
  paged AS (
    SELECT * FROM matching_with_total
    ORDER BY {_ORDER.format(p="")}
    LIMIT :limit OFFSET :offset
  )
  SELECT
    (to_jsonb(p.*) - 'total')
      || jsonb_build_object(
        'lines', COALESCE(
          (SELECT jsonb_agg(to_jsonb(l.*) ORDER BY l.sort_order) FROM public.journal_entry_lines l WHERE l.journal_entry_id = p.id),
          '[]'::jsonb
        ),
        'out_of_period', (p.fiscal_period_id IS DISTINCT FROM :period_id)
      ) AS entry,
    p.total AS total_count
  FROM paged p
  ORDER BY {_ORDER.format(p="p.")}
""")


async def list_fiscal_period_entries_with_related(
  session: AsyncSession,
  company_id: UUID | str,
  period_id: UUID | str,
  *,
  include_related: bool = True,
  status: str | None = None,
  date_from: str | None = None,
  date_to: str | None = None,
  sort_date: str | None = "desc",
  limit: int = 50,
  offset: int = 0,
  exclude_draft: bool = False,
  collapse_corrections: bool = False,
  series: str | None = None,
) -> list[tuple[dict[str, Any], int]]:
  """One page of the period's verifikat as (entry json with `lines` and `out_of_period`, total_count) rows."""
  rows = await session.execute(
    _LIST,
    {
      "company_id": str(company_id),
      "period_id": str(period_id),
      "include_related": include_related,
      "status": status,
      "date_from": date_from,
      "date_to": date_to,
      "sort_date": sort_date,
      "limit": limit,
      "offset": offset,
      "exclude_draft": exclude_draft,
      "collapse_corrections": collapse_corrections,
      "series": series,
    },
  )
  return [(r[0], int(r[1])) for r in rows]
