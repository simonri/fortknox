"""The ledger RPCs of the year end, as the SQL read them (db_objects: python_service):

- result_closing_entry_ids (migration 20260924202408): the entries that moved the year's result into equity;
- year_end_chain_entry_ids (20261024140100): the entries 'exclude-all-year-end' and the dimension reports leave out;
- compute_object_closing_balances (20261001213328), with its helper prior_opening_balance_lines (20261024140000,
  20261025120000): a year's closing balance per balance-sheet account and object bag.

The SQL functions were SECURITY INVOKER, so RLS showed a signed-in non-member no fiscal period and no entries. As
api.bookkeeping.trial_balance_aggregates does, every read here carries `app.current_user_id() IS NULL OR
public.caller_is_company_member(company)`; the trusted server path (no user) reads every company."""

from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_rpc import RpcError
from api.companies.entity_type import is_entity_type, result_closing_accounts

_TENANT_GUARD = "(app.current_user_id() IS NULL OR public.caller_is_company_member(CAST(:company_id AS uuid)))"

_RESULT_CLOSINGS = text(f"""
  SELECT x.id
  FROM (
    SELECT e.id
    FROM public.fiscal_periods fp
    JOIN public.journal_entries e ON e.id = fp.closing_entry_id
    WHERE fp.id = CAST(:fiscal_period_id AS uuid)
      AND fp.company_id = CAST(:company_id AS uuid)
      AND e.company_id = CAST(:company_id AS uuid)
      AND e.status = 'posted'
    UNION
    SELECT e.id
    FROM public.fiscal_periods fp
    JOIN public.journal_entries e
      ON e.fiscal_period_id = fp.id
     AND e.company_id = fp.company_id
     AND e.entry_date = fp.period_end
    JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
    WHERE fp.id = CAST(:fiscal_period_id AS uuid)
      AND fp.company_id = CAST(:company_id AS uuid)
      AND e.status = 'posted'
      AND e.reverses_id IS NULL
    GROUP BY e.id
    HAVING bool_and(
             (l.account_number >= '3' AND l.account_number < '9')
             OR l.account_number IN ('2099', '2019', '2069')
           )
       AND bool_or(l.account_number IN ('2099', '2019', '2069'))
       AND bool_or(l.account_number >= '3' AND l.account_number < '9')
  ) x
  WHERE {_TENANT_GUARD}
  ORDER BY x.id
""")

_CHAIN = text(f"""
  WITH ye_reversed AS (
    SELECT y.id
    FROM public.journal_entries y
    WHERE y.company_id = CAST(:company_id AS uuid)
      AND y.source_type = 'year_end'
      AND y.status = 'reversed'
  )
  SELECT e.id
  FROM public.journal_entries e
  WHERE e.company_id = CAST(:company_id AS uuid)
    AND {_TENANT_GUARD}
    AND e.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
    AND e.status IN ('posted', 'reversed')
    AND e.id IN (
      SELECT a.id FROM public.journal_entries a
      WHERE a.company_id = CAST(:company_id AS uuid) AND a.source_type = 'year_end'
      UNION
      SELECT b.id FROM public.journal_entries b
      WHERE b.reverses_id IN (SELECT id FROM ye_reversed)
      UNION
      SELECT c.id FROM public.journal_entries c
      WHERE c.correction_of_id IN (SELECT id FROM ye_reversed)
    )
""")

_IDS = bindparam("ids", type_=ARRAY(PgUUID(as_uuid=True)))

# A resultatavslut by shape that books a result account outside årets resultat. Usually none, and then the year's lines
# are never read.
_BOOKS_A_RESULT_ACCOUNT = text("""
  SELECT c.id
  FROM unnest(:ids) AS c(id)
  WHERE EXISTS (
    SELECT 1
    FROM public.journal_entry_lines l
    WHERE l.journal_entry_id = c.id
      AND l.account_number >= '3'
      AND l.account_number < '8990'
  )
""").bindparams(_IDS)

# Kept only when every such account it books is at zero for the year.
_LEAVES_THEM_AT_ZERO = text("""
  WITH touched AS (
    SELECT DISTINCT l.account_number
    FROM public.journal_entry_lines l
    WHERE l.journal_entry_id = ANY (:ids)
      AND l.account_number >= '3'
      AND l.account_number < '8990'
  ),
  open_accounts AS (
    SELECT l.account_number
    FROM public.journal_entries e
    JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
    WHERE e.company_id = CAST(:company_id AS uuid)
      AND e.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
      AND e.status IN ('posted', 'reversed')
      AND l.account_number IN (SELECT t.account_number FROM touched t)
    GROUP BY l.account_number
    HAVING round(sum(coalesce(l.credit_amount, 0) - coalesce(l.debit_amount, 0)), 2) <> 0
  )
  SELECT c.id
  FROM unnest(:ids) AS c(id)
  WHERE NOT EXISTS (
    SELECT 1
    FROM public.journal_entry_lines l
    WHERE l.journal_entry_id = c.id
      AND l.account_number IN (SELECT o.account_number FROM open_accounts o)
  )
""").bindparams(_IDS)


async def result_closing_entry_ids(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str) -> list[UUID]:
  """The ids (ordered) of the period's posted entries that moved its result into equity: fiscal_periods.closing_entry_id
  while posted, and every other posted, non-storno entry dated on period_end whose lines are all on result accounts
  (3-8) or on 2099/2019/2069, with at least one line on each."""
  return list(await session.scalars(_RESULT_CLOSINGS, {"company_id": str(company_id), "fiscal_period_id": str(fiscal_period_id)}))


async def year_end_chain_entry_ids(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str) -> list[UUID]:
  """The ids (ordered, distinct) of the period's posted or reversed entries that belong to its year end: every year_end
  entry, every storno or rättelse of a reversed year_end entry (company-wide), and a result_closing_entry_ids entry
  booked outside the year-end run that books a result account outside 8990-8999, when each such account it books is at
  zero for the year."""
  period = {"company_id": str(company_id), "fiscal_period_id": str(fiscal_period_id)}
  chain = set(await session.scalars(_CHAIN, period))
  others = [i for i in await result_closing_entry_ids(session, company_id, fiscal_period_id) if i not in chain]
  candidates = list(await session.scalars(_BOOKS_A_RESULT_ACCOUNT, {"ids": others})) if others else []
  if candidates:
    chain |= set(await session.scalars(_LEAVES_THEM_AT_ZERO, {**period, "ids": candidates}))
  return sorted(chain)


# prior_opening_balance_lines(p_company_id, p_period_start) as a CTE chain ending in `prior_opening_balance_lines`
# (account_number, debit_amount, credit_amount, dimensions). Binds :company_id, :period_start and
# :result_closing_account (prior_opening_balance_params), and :company_id's tenant guard. import_export's
# compute_prior_opening_balances sums the same lines.
PRIOR_OPENING_BALANCE_LINES = f"""
  ib_entries AS (
    -- The IB verifikat: tagged opening_balance and dated on the first day of its own fiscal year. One tagged on any
    -- other day (marked as IB in bank reconciliation before 20261006121003) is ordinary history below.
    SELECT je.id, je.entry_date, je.created_at
    FROM public.journal_entries je
    JOIN public.fiscal_periods fp ON fp.id = je.fiscal_period_id
    WHERE je.company_id = CAST(:company_id AS uuid)
      AND {_TENANT_GUARD}
      AND je.status = 'posted'
      AND je.entry_date < CAST(:period_start AS date)
      AND je.source_type = 'opening_balance'
      AND je.entry_date = fp.period_start
  ),
  ib_lines_ranked AS (
    -- Currently-effective IB lines only. Reversed originals and their stornos are both excluded (originals by status,
    -- stornos by source_type below). DENSE_RANK: every line of the earliest IB entry for the account.
    SELECT
      jel.account_number, jel.debit_amount, jel.credit_amount, jel.dimensions, ie.entry_date,
      DENSE_RANK() OVER (PARTITION BY jel.account_number ORDER BY ie.entry_date ASC, ie.created_at ASC, ie.id ASC) AS rnk
    FROM ib_entries ie
    JOIN public.journal_entry_lines jel ON jel.journal_entry_id = ie.id
    WHERE substr(jel.account_number, 1, 1) BETWEEN '1' AND '2'
  ),
  earliest_ib AS (
    SELECT r.account_number, r.debit_amount, r.credit_amount, r.dimensions, r.entry_date
    FROM ib_lines_ranked r
    WHERE r.rnk = 1
  ),
  history_lines AS (
    -- Non-IB, non-storno posted lines. Excluding source_type = 'storno' pairs with the status = 'posted' filter on
    -- reversed originals so a cancelled entry contributes zero on both sides.
    SELECT jel.account_number, jel.debit_amount, jel.credit_amount, jel.dimensions, je.entry_date
    FROM public.journal_entry_lines jel
    JOIN public.journal_entries je ON je.id = jel.journal_entry_id
    WHERE je.company_id = CAST(:company_id AS uuid)
      AND {_TENANT_GUARD}
      AND je.status = 'posted'
      AND je.entry_date < CAST(:period_start AS date)
      AND je.source_type <> 'storno'
      AND NOT EXISTS (SELECT 1 FROM ib_entries ie WHERE ie.id = je.id)
      AND substr(jel.account_number, 1, 1) BETWEEN '1' AND '2'
  ),
  ended_years AS (
    -- Every fiscal year that ended before the requested start, with the end of the year before it: a line belongs to
    -- the year whose (previous_end, period_end] range holds its date.
    SELECT fp.period_end, LAG(fp.period_end) OVER (ORDER BY fp.period_end) AS previous_end
    FROM public.fiscal_periods fp
    WHERE fp.company_id = CAST(:company_id AS uuid)
      AND {_TENANT_GUARD}
      AND fp.period_end < CAST(:period_start AS date)
  ),
  virtual_closings AS (
    -- Every one of these entries balances, so what a year's lines leave class 1-2 out of balance by is exactly the
    -- result still on its result accounts (net debit here = profit there). One line per ended year that has one, on the
    -- form's closing account; none for a form without one.
    SELECT
      CAST(:result_closing_account AS text) AS account_number,
      CASE WHEN y.net_debit < 0 THEN -y.net_debit ELSE 0 END AS debit_amount,
      CASE WHEN y.net_debit > 0 THEN y.net_debit ELSE 0 END AS credit_amount,
      CAST('{{}}' AS jsonb) AS dimensions,
      y.period_end AS entry_date
    FROM (
      SELECT ey.period_end, SUM(d.net_debit) AS net_debit
      FROM ended_years ey
      JOIN (
        SELECT h.entry_date, SUM(coalesce(h.debit_amount, 0) - coalesce(h.credit_amount, 0)) AS net_debit
        FROM history_lines h
        GROUP BY h.entry_date
      ) d
        ON d.entry_date <= ey.period_end
       AND (ey.previous_end IS NULL OR d.entry_date > ey.previous_end)
      GROUP BY ey.period_end
      HAVING SUM(d.net_debit) <> 0
    ) y
    WHERE CAST(:result_closing_account AS text) IS NOT NULL
  ),
  non_ib_lines AS (
    -- The virtual closings count as activity on their day, as a booked closing would.
    SELECT h.account_number, h.debit_amount, h.credit_amount, h.dimensions, h.entry_date FROM history_lines h
    UNION ALL
    SELECT v.account_number, v.debit_amount, v.credit_amount, v.dimensions, v.entry_date FROM virtual_closings v
  ),
  effective_ib AS (
    -- Keep the earliest IB for an account only if no non-IB activity predates it. A later-year IB for an account with
    -- prior-year transactions is a restatement of the prior UB, already summed in non_ib_lines. Decided per account,
    -- never per bag.
    SELECT eib.account_number, eib.debit_amount, eib.credit_amount, eib.dimensions
    FROM earliest_ib eib
    WHERE NOT EXISTS (
      SELECT 1 FROM non_ib_lines nil WHERE nil.account_number = eib.account_number AND nil.entry_date < eib.entry_date
    )
  ),
  prior_opening_balance_lines AS (
    SELECT e.account_number, e.debit_amount, e.credit_amount, e.dimensions FROM effective_ib e
    UNION ALL
    SELECT n.account_number, n.debit_amount, n.credit_amount, n.dimensions FROM non_ib_lines n
  )
"""

_ENTITY_TYPE = text(f"SELECT c.entity_type FROM public.companies c WHERE c.id = CAST(:company_id AS uuid) AND {_TENANT_GUARD}")


async def prior_opening_balance_params(session: AsyncSession, company_id: UUID | str, period_start: date) -> dict[str, Any]:
  """What PRIOR_OPENING_BALANCE_LINES binds. The closing account is result_closing_account(entity_type): None for an
  unknown form, whose results stay untransferred."""
  form = await session.scalar(_ENTITY_TYPE, {"company_id": str(company_id)})
  account = result_closing_accounts(form)["closing"] if is_entity_type(form) else None
  return {"company_id": str(company_id), "period_start": period_start, "result_closing_account": account}


_PERIOD = text(f"""
  SELECT fp.period_start, fp.opening_balance_entry_id
  FROM public.fiscal_periods fp
  WHERE fp.id = CAST(:fiscal_period_id AS uuid)
    AND fp.company_id = CAST(:company_id AS uuid)
    AND {_TENANT_GUARD}
""")

_OBJECT_CLOSING_BALANCES = text(f"""
  WITH {PRIOR_OPENING_BALANCE_LINES},
  ib AS (
    -- The year's IB as getOpeningBalances reads it: the linked IB entry's lines (no status filter), or the
    -- prior-history fallback.
    SELECT l.account_number, l.debit_amount, l.credit_amount, l.dimensions
    FROM public.journal_entry_lines l
    JOIN public.journal_entries e ON e.id = l.journal_entry_id
    WHERE e.id = CAST(:ob_entry_id AS uuid)
      AND e.company_id = CAST(:company_id AS uuid)
    UNION ALL
    SELECT p.account_number, p.debit_amount, p.credit_amount, p.dimensions
    FROM prior_opening_balance_lines p
    WHERE CAST(:ob_entry_id AS uuid) IS NULL
  ),
  activity AS (
    -- The year's lines as the trial balance reads them with the closing entry included: posted and reversed entries of
    -- the period, the IB entry excluded (it is the IB above).
    SELECT l.account_number, l.debit_amount, l.credit_amount, l.dimensions
    FROM public.journal_entry_lines l
    JOIN public.journal_entries e ON e.id = l.journal_entry_id
    WHERE e.company_id = CAST(:company_id AS uuid)
      AND e.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
      AND e.status IN ('posted', 'reversed')
      AND (CAST(:ob_entry_id AS uuid) IS NULL OR e.id <> CAST(:ob_entry_id AS uuid))
  ),
  projected AS (
    SELECT
      x.account_number,
      x.debit_amount - x.credit_amount AS net,
      (SELECT COALESCE(jsonb_object_agg(k.key, k.value), CAST('{{}}' AS jsonb))
         FROM jsonb_each(x.dimensions) AS k(key, value)
        WHERE k.key = ANY (CAST(:dim_nos AS text[]))) AS bag
    FROM (SELECT * FROM ib UNION ALL SELECT * FROM activity) x
    WHERE substr(x.account_number, 1, 1) BETWEEN '1' AND '2'
      AND x.dimensions <> CAST('{{}}' AS jsonb)
  )
  SELECT pr.account_number, pr.bag, SUM(pr.net) AS net
  FROM projected pr
  WHERE pr.bag <> CAST('{{}}' AS jsonb)
  GROUP BY pr.account_number, pr.bag
  HAVING SUM(pr.net) <> 0
  ORDER BY pr.account_number, CAST(pr.bag AS text)
""")


async def compute_object_closing_balances(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, dim_nos: Sequence[str]
) -> list[dict[str, Any]]:
  """The year's closing balance per (balance-sheet account, bag projected onto `dim_nos`), rows {account_number,
  dimensions, net}, zero balances left out. Raises RpcError P0002 for a period that is not the company's."""
  ids = {"company_id": str(company_id), "fiscal_period_id": str(fiscal_period_id)}
  period = (await session.execute(_PERIOD, ids)).one_or_none()
  if period is None:
    raise RpcError(f"compute_object_closing_balances: fiscal period {fiscal_period_id} not found for company", "P0002")
  if not dim_nos:
    return []
  rows = await session.execute(
    _OBJECT_CLOSING_BALANCES,
    {
      **await prior_opening_balance_params(session, company_id, period.period_start),
      **ids,
      "ob_entry_id": str(period.opening_balance_entry_id) if period.opening_balance_entry_id else None,
      "dim_nos": list(dim_nos),
    },
  )
  return [{"account_number": row.account_number, "dimensions": row.bag, "net": row.net} for row in rows]
