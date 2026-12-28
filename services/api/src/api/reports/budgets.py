"""The budget grid's save and the actuals a budget is compared with (ports of the upsert_budget_lines, upsert_budget_lines_preview
and get_account_month_actuals RPCs of migration 20261031121100_budgets.sql, called by src/lib/budgets/service.ts)."""

import json
import re
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, NamedTuple, TypedDict
from uuid import UUID

from sqlalchemy import bindparam, delete, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_rpc import RpcError, as_rpc_error, context_user
from api.closing import service as closing
from api.companies.permissions import caller_can_write_company
from api.models.bookkeeping import FiscalPeriod
from api.models.ledger import Account
from api.models.platform import Budget, BudgetLine
from api.models.reports import LedgerAccountDaysCompany

_ORE = Decimal("0.01")
_RESULT_ACCOUNT = re.compile(r"[3-8][0-9]{3}")
_DIMENSION_NUMBER = re.compile(r"[1-9][0-9]*")
_DIMENSION_CODE = re.compile(r'[^"{}]{1,40}')


class _Cell(NamedTuple):
  account_number: str
  month: date
  dimensions: dict[str, Any]
  amount: Decimal

  @property
  def key(self) -> tuple[str, date, frozenset[tuple[str, str]]]:
    return self.account_number, self.month, frozenset(self.dimensions.items())


class _Plan(NamedTuple):
  """What a save would do: the refusal or the counts it answers, and the cells it writes."""

  answer: dict[str, Any]
  company_id: UUID | None = None
  written: Sequence[_Cell] = ()
  removed: Sequence[UUID] = ()


def _invalid(message: str, **details: Any) -> _Plan:
  return _Plan({"ok": False, "code": "VALIDATION_ERROR", "message": message, **details})


def _refused(code: str, **details: Any) -> _Plan:
  return _Plan({"ok": False, "code": code, **details})


def _well_formed_tag(dimensions: Mapping[str, Any]) -> bool:
  return all(_DIMENSION_NUMBER.fullmatch(no) and isinstance(code, str) and _DIMENSION_CODE.fullmatch(code) for no, code in dimensions.items())


async def _plan(session: AsyncSession, budget_id: UUID | str, lines: Sequence[Mapping[str, Any]]) -> _Plan:
  budget = (
    await session.execute(
      select(Budget.id, Budget.company_id, Budget.fiscal_period_id, Budget.name, Budget.archived_at).where(Budget.id == UUID(str(budget_id)))
    )
  ).one_or_none()
  if budget is None:
    return _refused("BUDGET_NOT_FOUND")
  if budget.archived_at is not None:
    return _refused("BUDGET_ARCHIVED", budget_name=budget.name)

  cells: list[_Cell] = []
  complete = True
  for line in lines:
    account, month, amount = line.get("account_number"), line.get("month"), line.get("amount")
    tag = line.get("dimensions")
    dimensions = {} if tag is None else tag
    try:
      parsed_month = None if month is None else date.fromisoformat(str(month))
      # round(numeric, 2): halves away from zero.
      ore = None if amount is None else Decimal(str(amount)).quantize(_ORE, ROUND_HALF_UP)
    except (ValueError, InvalidOperation):
      return _invalid("every line needs a month (YYYY-MM-01) and a numeric amount")
    if account is None or parsed_month is None or ore is None or not isinstance(dimensions, Mapping):
      complete = False
    else:
      cells.append(_Cell(str(account), parsed_month, dict(dimensions), ore))
  if not complete:
    return _invalid("every line needs account_number, month and amount; dimensions is an object")

  # What the table's CHECKs refuse, answered here so the dry run and the save agree.
  if invalid := sorted({c.account_number for c in cells if not _RESULT_ACCOUNT.fullmatch(c.account_number)}):
    return _invalid("a budget covers resultatkonton 3000-8999 only", account_numbers=invalid)
  if any(c.amount.is_nan() or not _well_formed_tag(c.dimensions) for c in cells):
    return _invalid("every amount is a number and every dimension tag maps a SIE dimension number to a code of 1-40 characters")
  if len({c.key for c in cells}) != len(cells):
    return _refused("BUDGET_LINES_DUPLICATE")

  budgeted = {c.account_number for c in cells if c.amount != 0}
  in_chart = await session.scalars(select(Account.account_number).where(Account.company_id == budget.company_id, Account.account_number.in_(budgeted)))
  if missing := sorted(budgeted - set(in_chart)):
    return _refused("BUDGET_ACCOUNT_NOT_FOUND", account_numbers=missing)

  start, end = (await session.execute(select(FiscalPeriod.period_start, FiscalPeriod.period_end).where(FiscalPeriod.id == budget.fiscal_period_id))).one()
  if outside := sorted({c.month.isoformat() for c in cells if c.month.day != 1 or c.month < start.replace(day=1) or c.month > end}):
    return _refused("BUDGET_MONTH_OUTSIDE_YEAR", months=outside, period_start=start.isoformat(), period_end=end.isoformat())

  saved = await session.execute(
    select(BudgetLine.id, BudgetLine.account_number, BudgetLine.month, BudgetLine.dimensions, BudgetLine.amount).where(
      BudgetLine.budget_id == budget.id, BudgetLine.account_number.in_({c.account_number for c in cells})
    )
  )
  before = {_Cell(row.account_number, row.month, row.dimensions, row.amount).key: row for row in saved}
  new = [c for c in cells if c.amount != 0 and c.key not in before]
  changed = [c for c in cells if c.amount != 0 and c.key in before and before[c.key].amount != c.amount]
  removed = [before[c.key].id for c in cells if c.amount == 0 and c.key in before]
  counts = {"inserted": len(new), "updated": len(changed), "deleted": len(removed), "unchanged": len(cells) - len(new) - len(changed) - len(removed)}
  return _Plan({"ok": True, "budget_id": str(budget.id), **counts}, budget.company_id, [*new, *changed], removed)


# One statement for a whole year's cells: a parameter per value would pass the driver's limit.
_SAVE = text("""
  INSERT INTO budget_lines (budget_id, company_id, account_number, month, dimensions, amount)
  SELECT CAST(:budget_id AS uuid), CAST(:company_id AS uuid), i.account_number, i.month, i.dimensions, i.amount
  FROM jsonb_to_recordset(CAST(:cells AS jsonb)) AS i(account_number text, month date, dimensions jsonb, amount numeric)
  ON CONFLICT (budget_id, account_number, month, dimensions) DO UPDATE SET amount = EXCLUDED.amount
  WHERE budget_lines.amount IS DISTINCT FROM EXCLUDED.amount
""")


@as_rpc_error
async def upsert_budget_lines(session: AsyncSession, budget_id: UUID | str, lines: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  """Save every cell or none: `{ok: true, budget_id, inserted, updated, deleted, unchanged}` (an amount of 0 removes the cell), or
  `{ok: false, code, ...}` naming what is wrong. A caller who may read but not write the company is refused (42501)."""
  company_id = await session.scalar(select(Budget.company_id).where(Budget.id == UUID(str(budget_id))).with_for_update())
  if company_id is not None and await context_user(session) is not None and not await caller_can_write_company(session, company_id):
    raise RpcError(f"row-level security: no write access to company {company_id} for upsert_budget_lines", "42501")
  plan = await _plan(session, budget_id, lines)
  if plan.removed:
    await session.execute(delete(BudgetLine).where(BudgetLine.id.in_(plan.removed)).execution_options(synchronize_session=False))
  if plan.written:
    cells = [{**cell._asdict(), "month": cell.month.isoformat(), "amount": str(cell.amount)} for cell in plan.written]
    await session.execute(_SAVE, {"budget_id": str(budget_id), "company_id": str(plan.company_id), "cells": json.dumps(cells)})
  return plan.answer


async def upsert_budget_lines_preview(session: AsyncSession, budget_id: UUID | str, lines: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  """upsert_budget_lines' answer without writing."""
  return (await _plan(session, budget_id, lines)).answer


class AccountMonthActual(TypedDict):
  account_number: str
  month: date
  amount: Decimal


_EXCLUDED = bindparam("exclude_ids", type_=ARRAY(PgUUID(as_uuid=True)))
_ACTUALS_SCOPE = """
      e.company_id = CAST(:company_id AS uuid)
      AND e.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
      AND e.status IN ('posted', 'reversed')
"""
_ACTUALS_WINDOW = """
      (CAST(:from_date AS date) IS NULL OR s.entry_date >= CAST(:from_date AS date))
      AND (CAST(:to_date AS date) IS NULL OR s.entry_date <= CAST(:to_date AS date))
      AND s.account_number >= '3000' AND s.account_number <= '8999'
"""

# The day summaries hold the year-end chain too: its lines are taken back out as negative rows (ledger_period_account_days,
# ledger_period_dimension_days).
_ACTUALS_FROM_DAYS = text(f"""
  SELECT s.account_number, date_trunc('month', s.entry_date::timestamp)::date AS month, sum(s.debit - s.credit) AS amount
  FROM (
    SELECT a.account_number, a.entry_date, a.debit, a.credit, a.line_count
    FROM ledger_account_days a
    WHERE CAST(:dim_no AS text) IS NULL
      AND a.company_id = CAST(:company_id AS uuid) AND a.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
    UNION ALL
    SELECT d.account_number, d.entry_date, d.debit, d.credit, d.line_count
    FROM ledger_dimension_days d
    WHERE d.dim_no = CAST(:dim_no AS text) AND d.code = CAST(:code AS text)
      AND d.company_id = CAST(:company_id AS uuid) AND d.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
    UNION ALL
    SELECT l.account_number, e.entry_date, -coalesce(l.debit_amount, 0), -coalesce(l.credit_amount, 0), -1
    FROM journal_entries e
    JOIN journal_entry_lines l ON l.journal_entry_id = e.id
    WHERE {_ACTUALS_SCOPE}
      AND e.id = ANY (:exclude_ids)
      AND (CAST(:dim_no AS text) IS NULL
           OR (jsonb_typeof(l.dimensions -> CAST(:dim_no AS text)) = 'string' AND l.dimensions ->> CAST(:dim_no AS text) = CAST(:code AS text)))
  ) s
  WHERE {_ACTUALS_WINDOW}
  GROUP BY 1, 2
  HAVING sum(s.line_count) > 0
  ORDER BY 1, 2
""").bindparams(_EXCLUDED)

_ACTUALS_FROM_LINES = text(f"""
  SELECT s.account_number, date_trunc('month', s.entry_date::timestamp)::date AS month, sum(s.amount) AS amount
  FROM (
    SELECT l.account_number, e.entry_date, coalesce(l.debit_amount, 0) - coalesce(l.credit_amount, 0) AS amount
    FROM journal_entries e
    JOIN journal_entry_lines l ON l.journal_entry_id = e.id
    WHERE {_ACTUALS_SCOPE}
      AND e.id <> ALL (:exclude_ids)
      AND (CAST(:dimensions AS jsonb) IS NULL OR l.dimensions @> CAST(:dimensions AS jsonb))
  ) s
  WHERE {_ACTUALS_WINDOW}
  GROUP BY 1, 2
  ORDER BY 1, 2
""").bindparams(_EXCLUDED)


async def get_account_month_actuals(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: UUID | str,
  from_: date | None = None,
  to: date | None = None,
  dimensions: Mapping[str, str] | None = None,
) -> list[AccountMonthActual]:
  """Per resultatkonto and month of the year: debit minus credit of the posted lines (from the ledger summaries when the company
  has them, else from the lines), without the year-end chain, filtered by containment of `dimensions`. Nothing for a year of
  another company."""
  company, period = UUID(str(company_id)), UUID(str(fiscal_period_id))
  if await session.scalar(select(FiscalPeriod.id).where(FiscalPeriod.id == period, FiscalPeriod.company_id == company)) is None:
    return []
  # The summaries answer no filter, or one value; a line must carry every value of a filter on several.
  summarised = len(dimensions or {}) <= 1 and await session.get(LedgerAccountDaysCompany, company) is not None
  dim_no, code = next(iter((dimensions or {}).items()), (None, None))
  params = {
    "company_id": str(company),
    "fiscal_period_id": str(period),
    "from_date": from_,
    "to_date": to,
    "exclude_ids": [UUID(str(i)) for i in await closing.year_end_chain_entry_ids(session, company, period)],
    **({"dim_no": dim_no, "code": code} if summarised else {"dimensions": None if dimensions is None else json.dumps(dict(dimensions))}),
  }
  rows = await session.execute(_ACTUALS_FROM_DAYS if summarised else _ACTUALS_FROM_LINES, params)
  return [AccountMonthActual(account_number=r.account_number, month=r.month, amount=r.amount) for r in rows]
