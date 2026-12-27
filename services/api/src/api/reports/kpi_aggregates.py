"""The KPI report's ledger sums in one pass (port of src/lib/reports/kpi-aggregates.ts and of the
`get_kpi_report_aggregates(p_company_id, p_fiscal_period_id, p_ob_entry_id)` RPC, db_objects: reports, python_service).

Once ledger_account_days is built for the company the sums come from the day summaries, less the left-out entries' own lines;
otherwise from the lines. The two agree. As in the RPC (SECURITY INVOKER) a signed-in non-member reads nothing.
"""

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.closing import year_end_entries as closing
from api.common.db_error import db_error
from api.reports import trial_balance
from api.reports.opening_balances import AccountSums, add_activity


class KpiAccountSums(TypedDict):
  account_number: str
  debit: Decimal
  credit: Decimal


class KpiMonthlyBucket(TypedDict):
  """`month` is the calendar month, 1 to 12."""

  year: int
  month: int
  income: Decimal
  expenses: Decimal


class KpiAggregates(TypedDict):
  """The period's sums per account (`tb`), the same without the year-end chain, the opening balance entry's own lines, and the
  result accounts per month without the year-end chain."""

  tb: list[KpiAccountSums]
  tb_ex_year_end: list[KpiAccountSums]
  ob: list[KpiAccountSums]
  monthly: list[KpiMonthlyBucket]


_MEMBER = "(app.current_user_id() IS NULL OR public.caller_is_company_member(CAST(:company_id AS uuid)))"
_READY = text(f"SELECT EXISTS (SELECT 1 FROM public.ledger_account_days_companies r WHERE r.company_id = CAST(:company_id AS uuid)) AND {_MEMBER}")

# (account, day, debit, credit, net_debit, net_credit, line_count): ledger_period_account_days, and the lines in its shape.
_FROM_DAYS = """
  SELECT d.account_number, d.entry_date, d.debit, d.credit, d.net_debit, d.net_credit, d.line_count
  FROM public.ledger_account_days d
  WHERE d.company_id = CAST(:company_id AS uuid) AND d.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
  UNION ALL
  SELECT l.account_number, e.entry_date, -coalesce(l.debit_amount, 0), -coalesce(l.credit_amount, 0),
         -greatest(l.debit_amount - l.credit_amount, 0), -greatest(l.credit_amount - l.debit_amount, 0), -1
  FROM public.journal_entries e
  JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
  WHERE e.id = ANY (:exclude_ids)
    AND e.company_id = CAST(:company_id AS uuid)
    AND e.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
    AND e.status IN ('posted', 'reversed')
"""
_FROM_LINES = f"""
  SELECT l.account_number, e.entry_date, coalesce(l.debit_amount, 0) AS debit, coalesce(l.credit_amount, 0) AS credit,
         greatest(l.debit_amount - l.credit_amount, 0) AS net_debit, greatest(l.credit_amount - l.debit_amount, 0) AS net_credit, 1 AS line_count
  FROM public.journal_entries e
  JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
  WHERE e.company_id = CAST(:company_id AS uuid)
    AND {_MEMBER}
    AND e.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
    AND e.status IN ('posted', 'reversed')
    AND e.id <> ALL (:exclude_ids)
"""
_SUMS = """
  SELECT d.account_number, sum(d.debit) AS debit, sum(d.credit) AS credit
  FROM ({source}) d
  GROUP BY d.account_number
  HAVING sum(d.line_count) > 0
  ORDER BY d.account_number
"""
# Class 3 is income and 4-7 expenses; class 8 but årets resultat (8990-8999) counts by each line's own sign.
_MONTHS = """
  SELECT EXTRACT(YEAR FROM d.entry_date)::int AS year,
         EXTRACT(MONTH FROM d.entry_date)::int AS month,
         coalesce(sum(d.net_credit - d.net_debit) FILTER (WHERE d.account_number ~ '^3'), 0)
           + coalesce(sum(d.net_credit) FILTER (WHERE d.account_number ~ '^8' AND d.account_number NOT BETWEEN '8990' AND '8999'), 0) AS income,
         coalesce(sum(d.net_debit - d.net_credit) FILTER (WHERE d.account_number ~ '^[4-7]'), 0)
           + coalesce(sum(d.net_debit) FILTER (WHERE d.account_number ~ '^8' AND d.account_number NOT BETWEEN '8990' AND '8999'), 0) AS expenses
  FROM ({source}) d
  WHERE d.account_number ~ '^[3-8]'
  GROUP BY 1, 2
  HAVING sum(d.line_count) > 0
  ORDER BY 1, 2
"""
_EXCLUDE = bindparam("exclude_ids", type_=ARRAY(PgUUID(as_uuid=True)))
_SUMS_OF = {ready: text(_SUMS.format(source=source)).bindparams(_EXCLUDE) for ready, source in ((True, _FROM_DAYS), (False, _FROM_LINES))}
_MONTHS_OF = {ready: text(_MONTHS.format(source=source)).bindparams(_EXCLUDE) for ready, source in ((True, _FROM_DAYS), (False, _FROM_LINES))}
# No status filter: get_opening_balances only checks the id and the company.
_OPENING = text(f"""
  SELECT l.account_number, coalesce(sum(l.debit_amount), 0) AS debit, coalesce(sum(l.credit_amount), 0) AS credit
  FROM public.journal_entry_lines l
  JOIN public.journal_entries e ON e.id = l.journal_entry_id
  WHERE e.id = CAST(:ob_entry_id AS uuid) AND e.company_id = CAST(:company_id AS uuid) AND {_MEMBER}
  GROUP BY l.account_number
  ORDER BY l.account_number
""")


async def fetch_kpi_aggregates(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, ob_entry_id: UUID | str | None) -> KpiAggregates:
  """fetchKpiAggregates: one period's KpiAggregates, `ob_entry_id` left out of all but `ob`. Raises on a failed read."""
  scope = {"company_id": str(company_id), "fiscal_period_id": str(fiscal_period_id)}
  opening = [] if ob_entry_id is None else [UUID(str(ob_entry_id))]
  try:
    year_end = [UUID(str(i)) for i in await closing.year_end_chain_entry_ids(session, company_id, fiscal_period_id)]
    ready = (await session.execute(_READY, {"company_id": str(company_id)})).scalar_one()
    before_closing = {**scope, "exclude_ids": [*opening, *year_end]}
    tb = await session.execute(_SUMS_OF[ready], {**scope, "exclude_ids": opening})
    tb_ex_year_end = await session.execute(_SUMS_OF[ready], before_closing)
    monthly = await session.execute(_MONTHS_OF[ready], before_closing)
    ob = await session.execute(_OPENING, {"company_id": str(company_id), "ob_entry_id": str(ob_entry_id)}) if opening else None
  except DBAPIError as error:
    raise db_error(error, "get_kpi_report_aggregates failed") from error
  return KpiAggregates(
    tb=_account_sums(tb),
    tb_ex_year_end=_account_sums(tb_ex_year_end),
    ob=_account_sums(ob or ()),
    monthly=[KpiMonthlyBucket(year=row.year, month=row.month, income=row.income, expenses=row.expenses) for row in monthly],
  )


def _account_sums(rows: Iterable[Any]) -> list[KpiAccountSums]:
  return [KpiAccountSums(account_number=row.account_number, debit=row.debit, credit=row.credit) for row in rows]


def build_opening_balances(aggregates: Mapping[str, Any], prior_rows: Iterable[Mapping[str, Any]] | None) -> AccountSums:
  """buildOpeningBalances: the period's opening balances: its opening balance entry's sums, or, for a period without one, the rows
  of compute_prior_opening_balances (`prior_rows`)."""
  return _balances(aggregates["ob"] if prior_rows is None else prior_rows)


def build_trial_balance_rows(
  opening_balances: Mapping[str, Mapping[str, Any]], period_sums: Iterable[Mapping[str, Any]], account_map: Mapping[str, Mapping[str, Any]]
) -> list[trial_balance.TrialBalanceRow]:
  """buildTrialBalanceRows: the aggregates' sums as rows, through the trial balance's own row builder so the two cannot drift."""
  return trial_balance.build_trial_balance_rows(opening_balances, _balances(period_sums), account_map)


def _balances(rows: Iterable[Mapping[str, Any]]) -> AccountSums:
  balances: AccountSums = {}
  for row in rows:
    add_activity(balances, row["account_number"], row["debit"], row["credit"])
  return balances
