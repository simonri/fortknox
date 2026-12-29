"""What earlier years carry into a year: the opening balance of one without an IB verifikat of its own (the database function
compute_prior_opening_balances; db_objects: import_export, python_service, at f55bc8614).

Balance sheet accounts only, over the posted history before the day. An IB verifikat repeats what the years before it already
sum to, so only an account's earliest counts, and only when nothing comes before it. A year whose result was never moved to
equity gets a virtual closing on the form's result account, so that the balances sum to zero.

The ledger's day summaries answer once the build cron has reached the company, less the lines they cannot tell apart
(reversed, stornos, IB); before that, or for a filter on several dimensions, the lines do. Both give the same."""

from collections.abc import Mapping
from datetime import date
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_rpc import as_rpc_error
from api.closing.year_end_entries import PRIOR_OPENING_BALANCE_LINES, prior_opening_balance_params
from api.common.js_json import js_stringify

# ledger_account_days_ready(p_company_id), for a caller that may read the company.
_ACCESS: Final = text("""
  SELECT app.current_user_id() IS NULL OR public.caller_is_company_member(CAST(:company_id AS uuid)) AS allowed,
         EXISTS (SELECT 1 FROM public.ledger_account_days_companies r WHERE r.company_id = CAST(:company_id AS uuid)) AS days_ready
""")

_FROM_LINES: Final = text(f"""
  WITH {PRIOR_OPENING_BALANCE_LINES}
  SELECT l.account_number, sum(l.debit_amount) AS debit, sum(l.credit_amount) AS credit
  FROM prior_opening_balance_lines l
  WHERE CAST(:dimensions AS jsonb) IS NULL OR l.dimensions @> CAST(:dimensions AS jsonb)
  GROUP BY l.account_number
""")

_FROM_DAYS: Final = text("""
  WITH left_out_lines AS MATERIALIZED (
    -- The lines of the counted entries before the period that the sum leaves
    -- out: reversed entries, stornos and IB verifikat. An IB verifikat is
    -- dated on the first day of its own fiscal year, as on the line path; an
    -- entry tagged opening_balance on any other day stays in the sums.
    SELECT l.account_number,
           coalesce(l.debit_amount, 0) AS debit,
           coalesce(l.credit_amount, 0) AS credit,
           l.dimensions,
           e.id AS entry_id,
           e.entry_date,
           e.created_at,
           e.status = 'posted' AND e.source_type = 'opening_balance' AS is_ib
    FROM public.journal_entries e
    JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
    WHERE e.company_id = CAST(:company_id AS uuid)
      AND e.entry_date < CAST(:period_start AS date)
      AND (e.status = 'reversed'
           OR (e.status = 'posted' AND e.source_type = 'storno')
           OR (e.status = 'posted' AND e.source_type = 'opening_balance'
               AND EXISTS (SELECT 1 FROM public.fiscal_periods fp
                           WHERE fp.id = e.fiscal_period_id AND fp.period_start = e.entry_date)))
      AND substr(l.account_number, 1, 1) BETWEEN '1' AND '2'
  ),
  earliest_ib AS (
    -- Every line of the earliest posted IB verifikat per account.
    SELECT r.account_number, r.debit, r.credit, r.dimensions, r.entry_date
    FROM (
      SELECT x.account_number, x.debit, x.credit, x.dimensions, x.entry_date,
             dense_rank() OVER (PARTITION BY x.account_number
                                ORDER BY x.entry_date, x.created_at, x.entry_id) AS rnk
      FROM left_out_lines x
      WHERE x.is_ib
    ) r
    WHERE r.rnk = 1
  ),
  ib_day AS (
    SELECT DISTINCT i.account_number, i.entry_date FROM earliest_ib i
  ),
  class12_days AS MATERIALIZED (
    -- The summaries before the period on the balance-sheet accounts.
    SELECT d.account_number, d.entry_date, d.debit, d.credit, d.line_count
    FROM public.ledger_account_days d
    WHERE d.company_id = CAST(:company_id AS uuid)
      AND d.entry_date < CAST(:period_start AS date)
      AND substr(d.account_number, 1, 1) BETWEEN '1' AND '2'
  ),
  account_days AS (
    -- The summaries before the period per account, and for an account with
    -- an IB verifikat how many of its lines come before that day.
    SELECT d.account_number,
           sum(d.debit) AS debit,
           sum(d.credit) AS credit,
           sum(d.line_count) AS line_count,
           coalesce(sum(d.line_count) FILTER (WHERE d.entry_date < b.entry_date), 0) AS before_ib
    FROM class12_days d
    LEFT JOIN ib_day b ON b.account_number = d.account_number
    GROUP BY d.account_number
  ),
  dimension_days AS (
    SELECT m.account_number, sum(m.debit) AS debit, sum(m.credit) AS credit, sum(m.line_count) AS line_count
    FROM public.ledger_dimension_days m
    WHERE CAST(:dim_no AS text) IS NOT NULL
      AND m.company_id = CAST(:company_id AS uuid)
      AND m.dim_no = CAST(:dim_no AS text)
      AND m.code = CAST(:code AS text)
      AND m.entry_date < CAST(:period_start AS date)
      AND substr(m.account_number, 1, 1) BETWEEN '1' AND '2'
    GROUP BY m.account_number
  ),
  counted AS (
    SELECT a.account_number, a.debit, a.credit, a.line_count FROM account_days a WHERE CAST(:dim_no AS text) IS NULL
    UNION ALL
    SELECT m.account_number, m.debit, m.credit, m.line_count FROM dimension_days m
  ),
  left_out AS (
    SELECT x.account_number, sum(x.debit) AS debit, sum(x.credit) AS credit, count(*) AS line_count
    FROM left_out_lines x
    WHERE CAST(:dimensions AS jsonb) IS NULL OR x.dimensions @> CAST(:dimensions AS jsonb)
    GROUP BY x.account_number
  ),
  left_out_before_ib AS (
    SELECT x.account_number, count(*) AS line_count
    FROM left_out_lines x
    JOIN ib_day b ON b.account_number = x.account_number
    WHERE x.entry_date < b.entry_date
    GROUP BY x.account_number
  ),
  ended_years AS (
    -- As on the line path: a day belongs to the year whose
    -- (previous_end, period_end] range holds it.
    SELECT fp.period_end,
           lag(fp.period_end) OVER (ORDER BY fp.period_end) AS previous_end
    FROM public.fiscal_periods fp
    WHERE fp.company_id = CAST(:company_id AS uuid)
      AND fp.period_end < CAST(:period_start AS date)
  ),
  history_days AS (
    -- The counted history's net debit per day (all of it, before any
    -- filter): the summary days less the left-out lines.
    SELECT h.entry_date, sum(h.net_debit) AS net_debit
    FROM (
      SELECT d.entry_date, d.debit - d.credit AS net_debit FROM class12_days d
      UNION ALL
      SELECT x.entry_date, x.credit - x.debit FROM left_out_lines x
    ) h
    GROUP BY h.entry_date
  ),
  virtual_closings AS (
    -- The line path's virtual closing lines, on the same sums.
    SELECT a.account_number,
           CASE WHEN y.net_debit < 0 THEN -y.net_debit ELSE 0 END AS debit,
           CASE WHEN y.net_debit > 0 THEN y.net_debit ELSE 0 END AS credit,
           y.period_end AS entry_date
    FROM (
      SELECT ey.period_end, sum(h.net_debit) AS net_debit
      FROM ended_years ey
      JOIN history_days h
        ON h.entry_date <= ey.period_end
       AND (ey.previous_end IS NULL OR h.entry_date > ey.previous_end)
      GROUP BY ey.period_end
      HAVING sum(h.net_debit) <> 0
    ) y
    CROSS JOIN (
      SELECT CAST(:result_closing_account AS text) AS account_number
    ) a
    WHERE a.account_number IS NOT NULL
  ),
  virtual_before_ib AS (
    SELECT v.account_number, count(*) AS line_count
    FROM virtual_closings v
    JOIN ib_day b ON b.account_number = v.account_number
    WHERE v.entry_date < b.entry_date
    GROUP BY v.account_number
  ),
  effective_ib AS (
    -- The earliest IB counts for an account with no counted line before it,
    -- a virtual closing included (decided before the filter, as on the line
    -- path).
    SELECT i.account_number, i.debit, i.credit
    FROM earliest_ib i
    LEFT JOIN account_days a ON a.account_number = i.account_number
    LEFT JOIN left_out_before_ib o ON o.account_number = i.account_number
    LEFT JOIN virtual_before_ib vb ON vb.account_number = i.account_number
    WHERE coalesce(a.before_ib, 0) - coalesce(o.line_count, 0) + coalesce(vb.line_count, 0) = 0
      AND (CAST(:dimensions AS jsonb) IS NULL OR i.dimensions @> CAST(:dimensions AS jsonb))
  ),
  prior_lines AS (
    SELECT c.account_number,
           c.debit - coalesce(o.debit, 0) AS debit,
           c.credit - coalesce(o.credit, 0) AS credit
    FROM counted c
    LEFT JOIN left_out o ON o.account_number = c.account_number
    WHERE c.line_count - coalesce(o.line_count, 0) > 0
  )
  SELECT u.account_number, sum(u.debit) AS debit, sum(u.credit) AS credit
  FROM (
    SELECT p.account_number, p.debit, p.credit FROM prior_lines p
    UNION ALL
    SELECT e.account_number, e.debit, e.credit FROM effective_ib e
    UNION ALL
    -- Untagged, as on the line path: a filter never matches them.
    SELECT v.account_number, v.debit, v.credit FROM virtual_closings v WHERE CAST(:dimensions AS jsonb) IS NULL
  ) u
  GROUP BY u.account_number
""")


@as_rpc_error
async def compute_prior_opening_balances(
  session: AsyncSession, company_id: UUID | str, period_start: str | date, dimensions: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
  """`{account_number, debit, credit}` per account, before `period_start`; with `dimensions`, only the lines that carry every
  one of them. A signed-in caller outside the company gets none."""
  access = (await session.execute(_ACCESS, {"company_id": str(company_id)})).mappings().one()
  if not access["allowed"]:
    return []
  first_day = period_start if isinstance(period_start, date) else date.fromisoformat(period_start)
  given = {
    **await prior_opening_balance_params(session, company_id, first_day),
    "dimensions": None if dimensions is None else js_stringify(dict(dimensions)),
  }
  # The summaries hold every line, or the lines of one dimension's code.
  tag = next(iter(dimensions.items())) if dimensions and len(dimensions) == 1 else None
  if access["days_ready"] and (dimensions is None or (tag is not None and isinstance(tag[1], str))):
    dim_no, code = tag or (None, None)
    rows = await session.execute(_FROM_DAYS, {**given, "dim_no": dim_no, "code": code})
  else:
    rows = await session.execute(_FROM_LINES, given)
  return [dict(row) for row in rows.mappings()]
