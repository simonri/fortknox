"""Budgets: named versions per räkenskapsår and their amounts per resultatkonto, month and dimension tag (port of
src/lib/budgets/service.ts). The one implementation behind the dashboard, v1 and MCP doors.

Rules that live in the database: one default per year (setting one takes it from the others), a unique name per year, months inside
the year, archived budgets read-only. Every write of amounts goes through the atomic grid save (upsert_budget_lines), so a copy or
a spread is saved exactly like a hand-edited grid. A budget is planning data, not räkenskapsinformation: it is deleted freely, and
any member who may write may write budgets."""

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.period_service import resolve_previous_fiscal_period
from api.bookkeeping.result_account_ranges import RESULTATKONTO_FIRST, RESULTATKONTO_LAST
from api.bookkeeping.rows import pg_error_message, pg_row
from api.models.ledger import Account
from api.models.platform import Budget, BudgetLine
from api.money import round_ore
from api.reports.budget_copy import AccountMonthAmount, copy_actuals_to_months
from api.reports.budget_months import first_day_of, fiscal_year_months, last_day_of, month_of, months_between
from api.reports.budget_schemas import (
  BudgetGridInput,
  BudgetVsActualInput,
  CopyActualsInput,
  CreateBudgetInput,
  GetBudgetInput,
  ListBudgetsInput,
  SpreadInput,
  UpdateBudgetInput,
  UpsertBudgetLinesInput,
)
from api.reports.budget_spread import profile_from_actuals, spread_by_profile, spread_evenly
from api.reports.budget_sums import read_budget_sums
from api.reports.budget_vs_actual import compute_budget_vs_actual
from api.reports.budgets import get_account_month_actuals, upsert_budget_lines, upsert_budget_lines_preview
from api.reports.repository import ReportRepository

_ZERO = Decimal(0)
_COLUMNS = (Budget.id, Budget.fiscal_period_id, Budget.name, Budget.is_default, Budget.archived_at, Budget.created_at, Budget.updated_at)


class BudgetFailure(Exception):
  """A refusal, on its way out of the operation (the `{ failure }` answers of the TS loaders)."""

  def __init__(self, code: str, details: Any = None) -> None:
    super().__init__(code)
    self.outcome = OperationOutcome(ok=False, code=code, details=details)


class BudgetRepository:
  def __init__(self, session: AsyncSession, company_id: UUID) -> None:
    self.session = session
    self.company_id = company_id

  def _budgets(self) -> Any:
    return select(*_COLUMNS).where(Budget.company_id == self.company_id)

  async def budgets(self, fiscal_period_id: str | None, include_archived: bool) -> list[dict[str, Any]]:
    query = self._budgets().order_by(Budget.created_at, Budget.id)
    if fiscal_period_id:
      query = query.where(Budget.fiscal_period_id == UUID(fiscal_period_id))
    if not include_archived:
      query = query.where(Budget.archived_at.is_(None))
    return [pg_row(row) for row in (await self.session.execute(query)).mappings()]

  async def budget(self, budget_id: str) -> dict[str, Any] | None:
    row = (await self.session.execute(self._budgets().where(Budget.id == UUID(budget_id)))).mappings().one_or_none()
    return pg_row(row) if row is not None else None

  async def default_budget(self, fiscal_period_id: str) -> dict[str, Any] | None:
    query = self._budgets().where(Budget.fiscal_period_id == UUID(fiscal_period_id), Budget.is_default.is_(True))
    row = (await self.session.execute(query)).mappings().one_or_none()
    return pg_row(row) if row is not None else None

  async def add(self, **values: Any) -> dict[str, Any]:
    async with self.session.begin_nested():
      row = (await self.session.execute(insert(Budget).values(company_id=self.company_id, **values).returning(*_COLUMNS))).mappings().one()
    return pg_row(row)

  async def change(self, budget_id: str, **values: Any) -> dict[str, Any] | None:
    statement = update(Budget).where(Budget.id == UUID(budget_id), Budget.company_id == self.company_id).values(**values).returning(*_COLUMNS)
    async with self.session.begin_nested():
      row = (await self.session.execute(statement.execution_options(synchronize_session=False))).mappings().one_or_none()
    return pg_row(row) if row is not None else None

  async def remove(self, budget_id: str) -> None:
    statement = delete(Budget).where(Budget.id == UUID(budget_id), Budget.company_id == self.company_id)
    await self.session.execute(statement.execution_options(synchronize_session=False))

  async def line_count(self, budget_id: str) -> int:
    query = select(func.count()).select_from(BudgetLine).where(BudgetLine.company_id == self.company_id, BudgetLine.budget_id == UUID(budget_id))
    return (await self.session.execute(query)).scalar_one()

  async def lines(self, budget_id: str, account_number: str | None, *, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
    """A page of the budget's lines, and how many there are."""
    where = [BudgetLine.company_id == self.company_id, BudgetLine.budget_id == UUID(budget_id)]
    if account_number:
      where.append(BudgetLine.account_number == account_number)
    query = select(BudgetLine.id, BudgetLine.account_number, BudgetLine.month, BudgetLine.dimensions, BudgetLine.amount).where(*where)
    page = await self.session.execute(query.order_by(BudgetLine.account_number, BudgetLine.month, BudgetLine.id).limit(limit).offset(offset))
    total = await self.session.execute(select(func.count()).select_from(BudgetLine).where(*where))
    return [dict(row) for row in page.mappings()], total.scalar_one()

  async def has_tagged_lines(self, budget_id: str) -> bool:
    query = select(BudgetLine.id).where(BudgetLine.company_id == self.company_id, BudgetLine.budget_id == UUID(budget_id), BudgetLine.dimensions != {})
    return (await self.session.execute(query.limit(1))).first() is not None

  async def account_names(self, account_numbers: Sequence[str]) -> dict[str, str]:
    query = select(Account.account_number, Account.account_name).where(Account.company_id == self.company_id, Account.account_number.in_(account_numbers))
    return {row.account_number: row.account_name for row in await self.session.execute(query)}

  async def result_account_names(self) -> dict[str, str]:
    query = select(Account.account_number, Account.account_name).where(
      Account.company_id == self.company_id, Account.account_number.between(RESULTATKONTO_FIRST, RESULTATKONTO_LAST)
    )
    return {row.account_number: row.account_name for row in await self.session.execute(query)}


def _repository(ctx: OperationContext) -> BudgetRepository:
  return BudgetRepository(ctx.session, ctx.company_id)


def to_budget_dto(row: Mapping[str, Any]) -> dict[str, Any]:
  """toBudgetDto: the public shape of a budget, qualified ids throughout."""
  return {
    "budget_id": row["id"],
    "fiscal_period_id": row["fiscal_period_id"],
    "name": row["name"],
    "is_default": row["is_default"],
    "archived": row["archived_at"] is not None,
    "archived_at": row["archived_at"],
    "created_at": row["created_at"],
    "updated_at": row["updated_at"],
  }


def _period_dto(period: Mapping[str, Any]) -> dict[str, Any]:
  return {"fiscal_period_id": period["id"], **{key: period[key] for key in ("name", "period_start", "period_end")}}


async def load_budget(ctx: OperationContext, budget_id: str) -> dict[str, Any]:
  budget = await _repository(ctx).budget(budget_id)
  if budget is None:
    raise BudgetFailure("BUDGET_NOT_FOUND", {"budget_id": budget_id})
  return budget


async def load_period(ctx: OperationContext, period_id: str) -> dict[str, Any]:
  period = await ReportRepository(ctx.session).fiscal_period(ctx.company_id, period_id)
  if period is None:
    raise BudgetFailure("PERIOD_NOT_FOUND", {"fiscal_period_id": period_id})
  return period


async def _load_source_period(ctx: OperationContext, budget_period: Mapping[str, Any], source_id: str | None) -> Mapping[str, Any]:
  """loadSourcePeriod: the year whose actuals a copy or a profile reads, the one named or the year before."""
  if source_id:
    return await load_period(ctx, source_id)
  previous = await resolve_previous_fiscal_period(ctx.session, ctx.company_id, budget_period)
  if previous is None:
    raise BudgetFailure("BUDGET_SOURCE_YEAR_NOT_FOUND", {"fiscal_period_id": budget_period["id"]})
  return previous


async def _refuse_taken_name(ctx: OperationContext, period_id: str, name: str, except_id: str | None = None) -> None:
  budgets = await _repository(ctx).budgets(period_id, include_archived=True)
  if any(b["id"] != except_id and b["name"].lower() == name.lower() for b in budgets):
    raise BudgetFailure("BUDGET_NAME_TAKEN", {"name": name})


def _write_failure(error: IntegrityError, name: str) -> BudgetFailure | None:
  """isNameTaken: the name rule's own violation. A race on the default is not a taken name."""
  return BudgetFailure("BUDGET_NAME_TAKEN", {"name": name}) if "budgets_name_per_year" in pg_error_message(error) else None


async def list_budgets(ctx: OperationContext, input_: ListBudgetsInput) -> OperationOutcome:
  include_archived = input_.include_archived in (True, "true")
  rows = await _repository(ctx).budgets(input_.fiscal_period_id, include_archived)
  return OperationOutcome(ok=True, data={"budgets": [to_budget_dto(row) for row in rows]})


async def get_budget(ctx: OperationContext, input_: GetBudgetInput) -> OperationOutcome:
  """getBudget: the budget and a page of its lines, by account and month, 1000 a page by default."""
  try:
    budget = await load_budget(ctx, input_.budget_id)
  except BudgetFailure as failure:
    return failure.outcome
  limit, offset = 1000 if input_.limit is None else input_.limit, input_.offset or 0
  rows, total = await _repository(ctx).lines(input_.budget_id, input_.account_number, limit=limit, offset=offset)
  lines = [
    {
      "budget_line_id": str(row["id"]),
      "account_number": row["account_number"],
      "month": month_of(row["month"].isoformat()),
      "dimensions": row["dimensions"] or {},
      "amount": row["amount"],
    }
    for row in rows
  ]
  data = {"budget": to_budget_dto(budget), "lines": lines, "total_lines": total, "has_more": offset + len(lines) < total}
  return OperationOutcome(ok=True, data=data)


async def create_budget(ctx: OperationContext, input_: CreateBudgetInput, *, dry_run: bool = False) -> OperationOutcome:
  try:
    period = await load_period(ctx, input_.fiscal_period_id)
    await _refuse_taken_name(ctx, input_.fiscal_period_id, input_.name)
    is_default = input_.is_default
    if is_default is None:
      is_default = not any(b["is_default"] for b in await _repository(ctx).budgets(input_.fiscal_period_id, include_archived=True))
    if dry_run:
      preview = {"fiscal_period_id": input_.fiscal_period_id, "fiscal_period_name": period["name"], "name": input_.name, "is_default": is_default}
      return OperationOutcome(ok=True, dry_run=True, preview=preview)
    try:
      row = await _repository(ctx).add(user_id=ctx.user_id, fiscal_period_id=UUID(input_.fiscal_period_id), name=input_.name, is_default=is_default)
    except IntegrityError as error:
      if (taken := _write_failure(error, input_.name)) is None:
        raise
      raise taken from error
  except BudgetFailure as failure:
    return failure.outcome
  return OperationOutcome(ok=True, data={"budget": to_budget_dto(row)}, created=True)


async def update_budget(ctx: OperationContext, input_: UpdateBudgetInput, *, dry_run: bool = False) -> OperationOutcome:
  try:
    budget = await load_budget(ctx, input_.budget_id)
    if input_.archived and input_.is_default:
      raise BudgetFailure("VALIDATION_ERROR", {"field": "is_default", "message": "An archived budget is never the default."})
    archived_after = budget["archived_at"] is not None if input_.archived is None else input_.archived
    if input_.is_default and archived_after:
      raise BudgetFailure("BUDGET_ARCHIVED", {"budget_id": budget["id"]})
    if input_.name is not None and input_.name != budget["name"]:
      await _refuse_taken_name(ctx, budget["fiscal_period_id"], input_.name, budget["id"])

    # The budget as it will be: archiving takes the default away.
    name = budget["name"] if input_.name is None else input_.name
    asked_default = budget["is_default"] if input_.is_default is None else input_.is_default
    is_default = not archived_after and asked_default
    if dry_run:
      preview = {"budget_id": budget["id"], "name": name, "is_default": is_default, "archived": archived_after}
      return OperationOutcome(ok=True, dry_run=True, preview=preview)
    archiving = archived_after != (budget["archived_at"] is not None)
    if name == budget["name"] and is_default == budget["is_default"] and not archiving:
      return OperationOutcome(ok=True, data={"budget": to_budget_dto(budget)})

    changes: dict[str, Any] = {"name": name, "is_default": is_default}
    if archiving:
      changes["archived_at"] = datetime.now(UTC) if archived_after else None
    try:
      row = await _repository(ctx).change(budget["id"], **changes)
    except IntegrityError as error:
      if (taken := _write_failure(error, name)) is None:
        raise
      raise taken from error
    if row is None:
      raise BudgetFailure("BUDGET_NOT_FOUND", {"budget_id": budget["id"]})
  except BudgetFailure as failure:
    return failure.outcome
  return OperationOutcome(ok=True, data={"budget": to_budget_dto(row)})


async def delete_budget(ctx: OperationContext, budget_id: str, *, dry_run: bool = False) -> OperationOutcome:
  try:
    budget = await load_budget(ctx, budget_id)
  except BudgetFailure as failure:
    return failure.outcome
  if dry_run:
    lines = await _repository(ctx).line_count(budget_id)
    return OperationOutcome(ok=True, dry_run=True, preview={"budget_id": budget_id, "name": budget["name"], "line_count": lines})
  await _repository(ctx).remove(budget_id)
  return OperationOutcome(ok=True, data={"deleted": True, "budget_id": budget_id})


async def save_lines(
  ctx: OperationContext, budget_id: str, cells: Sequence[AccountMonthAmount], dimensions: Sequence[Mapping[str, str] | None], *, dry_run: bool
) -> dict[str, Any]:
  """saveLines: every write of amounts, once the caller has found the budget in the company. The atomic grid save decides and
  writes; a dry run asks its preview for the same refusals and counts."""
  save = upsert_budget_lines_preview if dry_run else upsert_budget_lines
  lines = [
    {
      "account_number": cell["account_number"],
      "month": first_day_of(cell["month"]),
      "dimensions": dict(tag or {}),
      "amount": round_ore(cell["amount"]),
    }
    for cell, tag in zip(cells, dimensions, strict=True)
  ]
  answer = await save(ctx.session, budget_id, lines)
  if not answer["ok"]:
    raise BudgetFailure(answer["code"], {key: value for key, value in answer.items() if key not in ("ok", "code")})
  return {"budget_id": budget_id, **{count: answer[count] for count in ("inserted", "updated", "deleted", "unchanged")}}


def _saved(result: dict[str, Any], dry_run: bool) -> OperationOutcome:
  return OperationOutcome(ok=True, dry_run=True, preview=result) if dry_run else OperationOutcome(ok=True, data=result)


async def save_budget_lines(ctx: OperationContext, input_: UpsertBudgetLinesInput, *, dry_run: bool = False) -> OperationOutcome:
  """upsertBudgetLines."""
  cells: list[AccountMonthAmount] = [{"account_number": line.account_number, "month": line.month, "amount": line.amount} for line in input_.lines]
  try:
    await load_budget(ctx, input_.budget_id)
    counts = await save_lines(ctx, input_.budget_id, cells, [line.dimensions for line in input_.lines], dry_run=dry_run)
  except BudgetFailure as failure:
    return failure.outcome
  return _saved(counts, dry_run)


async def read_actuals(
  ctx: OperationContext, period_id: str, dimensions: Mapping[str, str] | None = None, from_: date | None = None, to: date | None = None
) -> list[AccountMonthAmount]:
  """readActuals: the booked result per resultatkonto and month ('YYYY-MM') of a year, SIE sign."""
  rows = await get_account_month_actuals(ctx.session, ctx.company_id, period_id, from_, to, dimensions or None)
  return [{"account_number": r["account_number"], "month": month_of(r["month"].isoformat()), "amount": r["amount"]} for r in rows]


async def _open_budget_and_period(ctx: OperationContext, budget_id: str) -> tuple[dict[str, Any], list[str]]:
  """The räkenskapsår of a budget that may be written, and its months."""
  budget = await load_budget(ctx, budget_id)
  if budget["archived_at"]:
    raise BudgetFailure("BUDGET_ARCHIVED", {"budget_id": budget_id})
  period = await load_period(ctx, budget["fiscal_period_id"])
  return period, fiscal_year_months(period["period_start"], period["period_end"])


async def copy_actuals_to_budget(ctx: OperationContext, input_: CopyActualsInput, *, dry_run: bool = False) -> OperationOutcome:
  try:
    period, months = await _open_budget_and_period(ctx, input_.budget_id)
    source = await _load_source_period(ctx, period, input_.source_fiscal_period_id)
    actuals = await read_actuals(ctx, source["id"], input_.dimensions)
    if input_.account_numbers:
      actuals = [a for a in actuals if a["account_number"] in input_.account_numbers]
    cells = copy_actuals_to_months(actuals, months, input_.percent_change or 0)
    counts = await save_lines(ctx, input_.budget_id, cells, [input_.dimensions] * len(cells), dry_run=dry_run)
  except BudgetFailure as failure:
    return failure.outcome
  accounts = list(dict.fromkeys(cell["account_number"] for cell in cells))
  return _saved({**counts, "source_fiscal_period_id": source["id"], "accounts": accounts}, dry_run)


async def spread_budget(ctx: OperationContext, input_: SpreadInput, *, dry_run: bool = False) -> OperationOutcome:
  try:
    period, months = await _open_budget_and_period(ctx, input_.budget_id)
    method, fell_back = input_.method or "even", False
    if method == "last_year":
      source = await _load_source_period(ctx, period, input_.source_fiscal_period_id)
      actuals = await read_actuals(ctx, source["id"], input_.dimensions)
      profile = profile_from_actuals({"month": a["month"], "amount": a["amount"]} for a in actuals if a["account_number"] == input_.account_number)
      spread, fell_back = spread_by_profile(input_.amount, months, profile)
    else:
      spread = spread_evenly(input_.amount, months)
    cells: list[AccountMonthAmount] = [{"account_number": input_.account_number, "month": m["month"], "amount": m["amount"]} for m in spread]
    counts = await save_lines(ctx, input_.budget_id, cells, [input_.dimensions] * len(cells), dry_run=dry_run)
  except BudgetFailure as failure:
    return failure.outcome
  result = {**counts, "account_number": input_.account_number, "method": method, "fell_back_to_even": fell_back, "months": spread}
  return _saved(result, dry_run)


async def budget_grid(ctx: OperationContext, input_: BudgetGridInput) -> OperationOutcome:
  """budgetGrid: the budget as the dashboard's account x month grid, summed in the database: the lines of one exact tag
  (editable), or all of them summed (read-only: a summed cell has no single line to write to)."""
  repository = _repository(ctx)
  try:
    budget = await load_budget(ctx, input_.budget_id)
    period = await load_period(ctx, budget["fiscal_period_id"])
  except BudgetFailure as failure:
    return failure.outcome

  has_tagged = await repository.has_tagged_lines(input_.budget_id)
  mode = "tag" if input_.dim_no else input_.mode or ("sum" if has_tagged else "untagged")
  dimensions = {"sum": None, "tag": {input_.dim_no: input_.dim_code}, "untagged": {}}[mode]
  months = fiscal_year_months(period["period_start"], period["period_end"])

  sums = await read_budget_sums(ctx.session, ctx.company_id, input_.budget_id, dimensions=dimensions, exact=dimensions is not None)
  by_account: dict[str, list[Decimal]] = {}
  for cell in sums:
    if cell["month"] in months:
      amounts = by_account.setdefault(cell["account_number"], [_ZERO] * len(months))
      amounts[months.index(cell["month"])] += cell["amount"]
  names = await repository.account_names(list(by_account))
  return OperationOutcome(
    ok=True,
    data={
      "budget": to_budget_dto(budget),
      "fiscal_period": _period_dto(period),
      "months": months,
      "mode": mode,
      "dimensions": dimensions,
      "editable": mode != "sum" and budget["archived_at"] is None,
      "has_tagged_lines": has_tagged,
      "rows": [{"account_number": account, "account_name": names.get(account), "amounts": by_account[account]} for account in sorted(by_account)],
    },
  )


async def _budget_to_compare(ctx: OperationContext, input_: BudgetVsActualInput) -> dict[str, Any]:
  """The budget named, or the default one of the year named."""
  if input_.budget_id:
    budget = await load_budget(ctx, input_.budget_id)
    if input_.fiscal_period_id and input_.fiscal_period_id != budget["fiscal_period_id"]:
      raise BudgetFailure("VALIDATION_ERROR", {"field": "fiscal_period_id", "message": "The budget belongs to another fiscal year."})
    return budget
  await load_period(ctx, input_.fiscal_period_id)
  default = await _repository(ctx).default_budget(input_.fiscal_period_id)
  if default is None:
    raise BudgetFailure("BUDGET_NONE_FOR_YEAR", {"fiscal_period_id": input_.fiscal_period_id})
  return default


async def budget_vs_actual(ctx: OperationContext, input_: BudgetVsActualInput) -> OperationOutcome:
  """budgetVsActual: a budget against the booked result, per resultatkonto and month, over the year or a window of its months."""
  try:
    budget = await _budget_to_compare(ctx, input_)
    period = await load_period(ctx, budget["fiscal_period_id"])
    year_months = fiscal_year_months(period["period_start"], period["period_end"])
    from_month, to_month = input_.from_month or year_months[0], input_.to_month or year_months[-1]
    if outside := [month for month in (from_month, to_month) if month not in year_months]:
      details = {"months": outside, "period_start": period["period_start"], "period_end": period["period_end"]}
      raise BudgetFailure("BUDGET_MONTH_OUTSIDE_YEAR", details)
  except BudgetFailure as failure:
    return failure.outcome

  dimensions = {input_.dim_no: input_.dim_code} if input_.dim_no and input_.dim_code else None
  first, last = date.fromisoformat(first_day_of(from_month)), date.fromisoformat(last_day_of(to_month))
  table = compute_budget_vs_actual(
    months=months_between(from_month, to_month),
    # Summed in the database: a budget per home is accounts x months x homes lines, and the table needs one figure per account and month.
    budget=await read_budget_sums(ctx.session, ctx.company_id, budget["id"], from_month=from_month, to_month=to_month, dimensions=dimensions),
    actual=await read_actuals(ctx, period["id"], dimensions, first, last),
    account_names=await _repository(ctx).result_account_names(),
  )
  return OperationOutcome(
    ok=True,
    data={
      "budget": to_budget_dto(budget),
      "fiscal_period": _period_dto(period),
      "from_month": from_month,
      "to_month": to_month,
      "dimension_filter": dimensions,
      **table,
    },
  )
