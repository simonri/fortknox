"""The verifikat list's period query as a service (db_objects python_service `list_fiscal_period_entries_with_related`,
its body at f55bc8614; ported by bookkeeping.api.02).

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

_LIST = text("""
  WITH period AS (
    SELECT period_start, period_end
    FROM public.fiscal_periods
    WHERE id = :period_id AND company_id = :company_id
  ),
  -- The originals a posted correction has replaced: the correction fold
  -- below. Collected once, so the fold is a hash anti-join; empty when the
  -- caller does not collapse.
  folded AS MATERIALIZED (
    SELECT x.correction_of_id AS id
    FROM public.journal_entries x
    WHERE :collapse_corrections IS NOT FALSE
      AND x.company_id = :company_id
      AND x.source_type = 'correction'
      AND x.status = 'posted'
      AND x.correction_of_id IS NOT NULL
  ),
  candidates AS (
    -- The year's own verifikat.
    SELECT je.id, je.entry_date, je.voucher_series, je.voucher_number,
           je.status, je.source_type, je.reverses_id
    FROM public.journal_entries je
    CROSS JOIN period p
    WHERE je.company_id = :company_id
      AND je.fiscal_period_id = :period_id
    UNION ALL
    -- Payments and credit notes booked in another year for an invoice of
    -- this one.
    SELECT je.id, je.entry_date, je.voucher_series, je.voucher_number,
           je.status, je.source_type, je.reverses_id
    FROM public.journal_entries je
    CROSS JOIN period p
    WHERE :include_related
      AND je.company_id = :company_id
      AND je.fiscal_period_id <> :period_id
      AND (
        (
          je.source_type IN ('invoice_paid','invoice_cash_payment','credit_note')
          AND EXISTS (
            SELECT 1 FROM public.invoices i
            WHERE i.id = je.source_id
              AND i.company_id = :company_id
              AND i.invoice_date BETWEEN p.period_start AND p.period_end
          )
        )
        OR (
          je.source_type IN ('supplier_invoice_paid','supplier_invoice_cash_payment','supplier_credit_note')
          AND EXISTS (
            SELECT 1 FROM public.supplier_invoices si
            WHERE si.id = je.source_id
              AND si.company_id = :company_id
              AND si.invoice_date BETWEEN p.period_start AND p.period_end
          )
        )
      )
  ),
  -- Read twice below (the total and the page), so it is computed once.
  matching AS MATERIALIZED (
    SELECT c.id, c.entry_date, c.voucher_series, c.voucher_number
    FROM candidates c
    WHERE (CAST(:status AS text) IS NULL OR c.status = :status)
      -- Hide cancelled by default; show them only when caller asks explicitly.
      AND (c.status <> 'cancelled' OR :status = 'cancelled')
      -- Voucher-series filter (single letter A-Z). Applied before the count
      -- so total_count reflects the filtered set: this is the #798 fix.
      AND (CAST(:series AS text) IS NULL OR c.voucher_series = :series)
      -- Drafts live on their own surface; exclude them only on the committed
      -- list. Ignored when the caller asked for an explicit status (so a
      -- status='draft' request is never self-cancelled), mirroring the route's
      -- direct-query path.
      AND (NOT :exclude_draft OR CAST(:status AS text) IS NOT NULL OR c.status <> 'draft')
      -- Collapse a correction group to the live correction: fold the reversed
      -- original and its storno once a posted correction has replaced them.
      -- A storno with no correction stays visible: it is the only row that
      -- carries its voucher number (#3149).
      AND NOT EXISTS (
        SELECT 1 FROM folded f
        WHERE f.id = CASE
          WHEN c.source_type = 'storno' THEN c.reverses_id
          ELSE c.id
        END
      )
      AND (CAST(CAST(:date_from AS text) AS date) IS NULL OR c.entry_date >= CAST(CAST(:date_from AS text) AS date))
      AND (CAST(CAST(:date_to AS text) AS date) IS NULL OR c.entry_date <= CAST(CAST(:date_to AS text) AS date))
  ),
  paged AS (
    SELECT m.id, m.entry_date, m.voucher_series, m.voucher_number
    FROM matching m
    ORDER BY
      CASE WHEN :sort_date = 'asc'  THEN m.entry_date END ASC  NULLS LAST,
      CASE WHEN :sort_date = 'desc' THEN m.entry_date END DESC NULLS LAST,
      CASE WHEN :sort_date = 'asc'  THEN m.voucher_series END ASC,
      CASE WHEN :sort_date = 'desc' THEN m.voucher_series END DESC,
      CASE WHEN :sort_date = 'asc'  THEN m.voucher_number END ASC,
      CASE WHEN :sort_date = 'desc' THEN m.voucher_number END DESC
    LIMIT :limit OFFSET :offset
  )
  SELECT
    to_jsonb(je.*)
      || jsonb_build_object(
        'lines', COALESCE(
          (SELECT jsonb_agg(to_jsonb(l.*) ORDER BY l.sort_order)
             FROM public.journal_entry_lines l
            WHERE l.journal_entry_id = je.id),
          '[]'::jsonb
        ),
        'out_of_period', (je.fiscal_period_id IS DISTINCT FROM :period_id)
      ) AS entry,
    (SELECT COUNT(*) FROM matching) AS total_count
  FROM paged p
  JOIN public.journal_entries je ON je.id = p.id
  ORDER BY
    CASE WHEN :sort_date = 'asc'  THEN p.entry_date END ASC  NULLS LAST,
    CASE WHEN :sort_date = 'desc' THEN p.entry_date END DESC NULLS LAST,
    CASE WHEN :sort_date = 'asc'  THEN p.voucher_series END ASC,
    CASE WHEN :sort_date = 'desc' THEN p.voucher_series END DESC,
    CASE WHEN :sort_date = 'asc'  THEN p.voucher_number END ASC,
    CASE WHEN :sort_date = 'desc' THEN p.voucher_number END DESC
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
