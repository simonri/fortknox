"""Port of the `get_trial_balance_aggregates(p_company_id, p_fiscal_period_id, p_closing_mode, p_from_date, p_to_date,
p_exclude_entry_id, p_dimensions)` RPC (db_objects: bookkeeping, python_service; migration 20260910163731 as rebuilt by
20260924202408_result_closing_entry_ids), ported early by bookkeeping.tests.02. It is the SQL side of
lib/reports/trial-balance.ts generateTrialBalance: per-account debit/credit sums for one fiscal period under one
ClosingEntryMode, split into a 'period' bucket and, for a sub-range, a 'rollforward' bucket.

- The base set is the period's posted AND reversed entries, minus `exclude_entry_id` (the opening-balance entry).
- 'include' keeps the year-end chain.
- 'exclude-final' drops closing's result_closing_entry_ids (the posted result transfers into equity) and fails closed
  on a closed period without closing_entry_id unless it was closed_externally.
- 'exclude-all-year-end' drops every year_end entry plus stornos and corrections of REVERSED year-end entries,
  company-wide.
- A from/to range buckets [period_start, from) as 'rollforward' and [from, to] as 'period' and drops entries after to.
- `dimensions` is jsonb containment on the line.

Tenancy: the SQL was SECURITY INVOKER, so RLS gave a signed-in non-member no fiscal period and no entries (an empty
result, never an error). As api.common.gl_lines does, every read here carries `app.current_user_id() IS NULL OR
public.caller_is_company_member(company)`; the trusted server path (no user) reads every company.
"""

import json
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Literal, TypedDict
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_rpc import RpcError
from api.closing.service import result_closing_entry_ids

ClosingEntryMode = Literal["include", "exclude-final", "exclude-all-year-end"]
CLOSING_ENTRY_MODES: tuple[str, ...] = ("include", "exclude-final", "exclude-all-year-end")


class TrialBalanceAggregate(TypedDict):
  bucket: Literal["period", "rollforward"]
  account_number: str
  debit: Decimal
  credit: Decimal


_TENANT_GUARD = "(app.current_user_id() IS NULL OR public.caller_is_company_member(:company_id))"

_PERIOD = text(f"""
  SELECT fp.period_start, fp.closing_entry_id, fp.is_closed, fp.closed_externally
  FROM public.fiscal_periods fp
  WHERE fp.id = :fiscal_period_id
    AND fp.company_id = :company_id
    AND {_TENANT_GUARD}
""")

_AGGREGATES = text(f"""
  WITH ye_reversed AS (
    -- Company-wide, no period filter: a storno in this period can reverse a year-end entry from another period.
    SELECT e.id
    FROM public.journal_entries e
    WHERE :closing_mode = 'exclude-all-year-end'
      AND e.company_id = :company_id
      AND e.source_type = 'year_end'
      AND e.status = 'reversed'
  ),
  entries AS (
    SELECT e.id, e.entry_date
    FROM public.journal_entries e
    WHERE e.company_id = :company_id
      AND {_TENANT_GUARD}
      AND e.fiscal_period_id = :fiscal_period_id
      AND e.status IN ('posted', 'reversed')
      AND (CAST(:exclude_entry_id AS uuid) IS NULL OR e.id <> CAST(:exclude_entry_id AS uuid))
      AND (
        :closing_mode <> 'exclude-all-year-end'
        OR (
          e.source_type IS DISTINCT FROM 'year_end'
          AND (e.reverses_id IS NULL
               OR e.reverses_id NOT IN (SELECT y.id FROM ye_reversed y))
          AND (e.correction_of_id IS NULL
               OR e.correction_of_id NOT IN (SELECT y.id FROM ye_reversed y))
        )
      )
      AND e.id <> ALL (:exclude_closing_ids)
  ),
  bucketed AS (
    SELECT e.id,
           CASE
             WHEN CAST(:roll_start AS date) IS NOT NULL
                  AND e.entry_date >= CAST(:roll_start AS date)
                  AND e.entry_date < CAST(:from_date AS date)
               THEN 'rollforward'
             WHEN (CAST(:from_date AS date) IS NULL OR e.entry_date >= CAST(:from_date AS date))
                  AND (CAST(:to_date AS date) IS NULL OR e.entry_date <= CAST(:to_date AS date))
               THEN 'period'
             ELSE NULL
           END AS bucket
    FROM entries e
  )
  SELECT b.bucket,
         l.account_number,
         sum(l.debit_amount) AS debit,
         sum(l.credit_amount) AS credit
  FROM public.journal_entry_lines l
  JOIN bucketed b ON b.id = l.journal_entry_id
  WHERE b.bucket IS NOT NULL
    AND (CAST(:dimensions AS jsonb) IS NULL OR l.dimensions @> CAST(:dimensions AS jsonb))
  GROUP BY b.bucket, l.account_number
  ORDER BY b.bucket, l.account_number
""").bindparams(bindparam("exclude_closing_ids", type_=ARRAY(PgUUID(as_uuid=True))))


async def get_trial_balance_aggregates(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: UUID | str,
  closing_mode: str | None,
  from_date: date | None = None,
  to_date: date | None = None,
  exclude_entry_id: UUID | str | None = None,
  dimensions: Mapping[str, str] | None = None,
) -> list[TrialBalanceAggregate]:
  """The RPC's jsonb array as rows, ordered by bucket then account number. Sums are numeric (Decimal), never float.

  Raises RpcError 22023 for an unknown closing mode and 23514 when 'exclude-final' would read a closed period that has
  no closing_entry_id (and was not closed externally): its statutory pre-closing balances cannot be generated."""
  if closing_mode is None or closing_mode not in CLOSING_ENTRY_MODES:
    raise RpcError(f"get_trial_balance_aggregates: unknown closing mode {closing_mode if closing_mode is not None else '<NULL>'}", "22023")

  period = (await session.execute(_PERIOD, {"company_id": str(company_id), "fiscal_period_id": str(fiscal_period_id)})).one_or_none()
  period_start: date | None = period.period_start if period is not None else None

  exclude_closing_ids: list[UUID] = []
  if closing_mode == "exclude-final":
    if period is not None and period.is_closed is True and period.closing_entry_id is None and period.closed_externally is not True:
      raise RpcError(
        "Closed fiscal period is missing closing_entry_id; statutory pre-closing balances cannot be generated safely",
        "23514",
      )
    # Posted entries only, so a reversed closing stays with its storno.
    exclude_closing_ids = list(await result_closing_entry_ids(session, company_id, fiscal_period_id))

  roll_start = period_start if from_date is not None and period_start is not None and from_date > period_start else None

  rows = await session.execute(
    _AGGREGATES,
    {
      "company_id": str(company_id),
      "fiscal_period_id": str(fiscal_period_id),
      "closing_mode": closing_mode,
      "exclude_entry_id": str(exclude_entry_id) if exclude_entry_id is not None else None,
      "exclude_closing_ids": [UUID(str(i)) for i in exclude_closing_ids],
      "roll_start": roll_start,
      "from_date": from_date,
      "to_date": to_date,
      "dimensions": json.dumps(dict(dimensions)) if dimensions is not None else None,
    },
  )
  return [TrialBalanceAggregate(bucket=row.bucket, account_number=row.account_number, debit=Decimal(row.debit), credit=Decimal(row.credit)) for row in rows]
