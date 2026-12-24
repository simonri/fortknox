"""The bank rows a fiscal period books twice (the bank_rows_booked_twice RPC of migration 20261127190000, python_service).

Read by the year-end readiness report as a reminder, never a blocker. guard_bank_row_single_booking refuses a second
posting of a bank row; the copies posted before that rule stand, and the owner reverses the extra ones before the year is
closed. Two or more posted verifikat of the period booked from the row (source_type bank_transaction, source_id) with the
same lines are copies, except one a posted storno reverses and one another bank row is booked on (its pointer or a voucher
link of any role). The copy the bank row names stays (its pointer or a bank_line link), else the first posted.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_BOOKED_TWICE = text("""
  WITH candidates AS MATERIALIZED (
    -- The plain count: rows two or more posted verifikat were booked from.
    SELECT j.source_id AS row_id
    FROM journal_entries j
    WHERE j.company_id = CAST(:company_id AS uuid)
      AND j.status = 'posted'
      AND j.source_type = 'bank_transaction'
      AND j.source_id IS NOT NULL
      -- The caller's row level security (SECURITY INVOKER): a signed-in non-member reads nothing.
      AND (app.current_user_id() IS NULL OR public.caller_is_company_member(CAST(:company_id AS uuid)))
    GROUP BY j.source_id
    HAVING count(*) >= 2
  ),
  standing AS MATERIALIZED (
    -- Their verifikat in the period that stand as the row's own booking.
    SELECT j.id, j.source_id AS row_id, j.voucher_series, j.voucher_number, j.committed_at
    FROM candidates c
    JOIN journal_entries j
      ON j.company_id = CAST(:company_id AS uuid)
     AND j.source_id = c.row_id
     AND j.status = 'posted'
     AND j.source_type = 'bank_transaction'
    WHERE j.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
      AND NOT EXISTS (
        SELECT 1 FROM journal_entries s
        WHERE s.reverses_id = j.id
          AND s.company_id = CAST(:company_id AS uuid)
          AND s.status = 'posted'
      )
      AND NOT EXISTS (
        SELECT 1 FROM transactions t
        WHERE t.journal_entry_id = j.id
          AND t.company_id = CAST(:company_id AS uuid)
          AND t.id <> j.source_id
      )
      AND NOT EXISTS (
        SELECT 1 FROM transaction_voucher_links k
        WHERE k.journal_entry_id = j.id
          AND k.company_id = CAST(:company_id AS uuid)
          AND k.transaction_id <> j.source_id
      )
  ),
  shaped AS (
    SELECT
      s.id, s.row_id, s.voucher_series, s.voucher_number, s.committed_at,
      -- The lines as one value: account, debit and credit, in one order.
      (
        SELECT string_agg(
                 l.account_number || ':' || round(coalesce(l.debit_amount, 0), 2)::text
                   || ':' || round(coalesce(l.credit_amount, 0), 2)::text,
                 ',' ORDER BY l.account_number, round(coalesce(l.debit_amount, 0), 2), round(coalesce(l.credit_amount, 0), 2))
        FROM journal_entry_lines l
        WHERE l.journal_entry_id = s.id
      ) AS lines,
      (
        EXISTS (
          SELECT 1 FROM transactions t
          WHERE t.id = s.row_id
            AND t.company_id = CAST(:company_id AS uuid)
            AND t.journal_entry_id = s.id
        )
        OR EXISTS (
          SELECT 1 FROM transaction_voucher_links k
          WHERE k.transaction_id = s.row_id
            AND k.journal_entry_id = s.id
            AND k.company_id = CAST(:company_id AS uuid)
            AND k.role = 'bank_line'
        )
      ) AS named
    FROM standing s
  ),
  sets AS (
    SELECT
      h.id, h.row_id, h.voucher_series, h.voucher_number, h.committed_at, h.named,
      count(*) OVER (PARTITION BY h.row_id, h.lines) AS copies,
      row_number() OVER (
        PARTITION BY h.row_id, h.lines
        ORDER BY h.named DESC, h.committed_at, h.voucher_number, h.id
      ) AS place
    FROM shaped h
  ),
  kept AS (
    SELECT DISTINCT ON (x.row_id) x.row_id, x.id, x.voucher_series, x.voucher_number
    FROM sets x
    WHERE x.copies >= 2 AND x.place = 1
    ORDER BY x.row_id, x.named DESC, x.committed_at, x.voucher_number, x.id
  ),
  extra AS (
    SELECT
      x.row_id,
      jsonb_agg(
        jsonb_build_object('journal_entry_id', x.id, 'voucher_series', x.voucher_series, 'voucher_number', x.voucher_number)
        ORDER BY x.voucher_series, x.voucher_number, x.id
      ) AS entries
    FROM sets x
    WHERE x.copies >= 2 AND x.place > 1
    GROUP BY x.row_id
  )
  SELECT k.row_id AS transaction_id, k.id AS kept_journal_entry_id, k.voucher_series AS kept_voucher_series,
         k.voucher_number AS kept_voucher_number, e.entries AS extra_entries
  FROM kept k
  JOIN extra e ON e.row_id = k.row_id
  ORDER BY k.voucher_series, k.voucher_number, k.row_id
""")


async def bank_rows_booked_twice(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str) -> list[dict[str, Any]]:
  """The RPC's rows, in the kept verifikat's order: transaction_id, kept_journal_entry_id, kept_voucher_series,
  kept_voucher_number and extra_entries, the other copies as `{journal_entry_id, voucher_series, voucher_number}`."""
  result = await session.execute(_BOOKED_TWICE, {"company_id": str(company_id), "fiscal_period_id": str(fiscal_period_id)})
  return [dict(row._mapping) for row in result]
