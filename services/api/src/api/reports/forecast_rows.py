"""Forecast rows (cash_forecast_rows): money a person or another system expects in or out (port of src/lib/forecast/rows.ts: listing,
a person's row and cancelling; its batch upsert is reports.api.11's, whose upsert_cash_forecast_rows RPC is a stub here).

Not bookkeeping: a row never reaches a verifikat. It is cancelled by status, never deleted."""

from collections.abc import Mapping
from typing import Annotated, Any, Literal
from uuid import UUID

from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.common.api_schemas._shared import IsoDate, Uuid
from api.common.port_stub import PortStub
from api.common.zod import OMIT, RefineCtx, ZCoerceInt, ZMoney, ZodModel, ZString, gt, gte, lte, max_len, min_len, trim, zod_refine
from api.models.platform import CashForecastRow, CashForecastRowStatus
from api.money import round_ore

type ForecastRowCategory = Literal["revenue", "payroll", "tax", "rent", "loan", "other"]
type ForecastRowConfidence = Literal["firm", "likely", "possible"]
type ForecastRowStatus = Literal["open", "realised", "superseded", "cancelled"]
type _ExternalSource = Annotated[ZString, trim(), min_len(1), max_len(100)]
type _ExternalId = Annotated[ZString, trim(), min_len(1), max_len(200)]

_COLUMNS = (
  CashForecastRow.id.label("cash_forecast_row_id"),
  CashForecastRow.expected_date,
  CashForecastRow.amount,
  CashForecastRow.direction,
  CashForecastRow.currency,
  CashForecastRow.category,
  CashForecastRow.source,
  CashForecastRow.external_source,
  CashForecastRow.external_id,
  CashForecastRow.confidence,
  CashForecastRow.dimension_value_id,
  CashForecastRow.invoice_id,
  CashForecastRow.supplier_invoice_id,
  CashForecastRow.status,
  CashForecastRow.matched_transaction_id,
  CashForecastRow.note,
  CashForecastRow.created_at,
  CashForecastRow.updated_at,
)


class ListForecastRowsInput(ZodModel):
  status: ForecastRowStatus = OMIT
  # First and last expected date, inclusive.
  from_: IsoDate = OMIT
  to: IsoDate = OMIT
  external_source: _ExternalSource = OMIT
  limit: Annotated[ZCoerceInt, gte(1), lte(500)] = OMIT
  offset: Annotated[ZCoerceInt, gte(0)] = OMIT


class CreateManualForecastRowInput(ZodModel):
  expected_date: IsoDate
  # SEK, positive; direction says which way.
  amount: Annotated[ZMoney, gt(0), lte(1_000_000_000)]
  direction: Literal["in", "out"]
  category: ForecastRowCategory
  confidence: ForecastRowConfidence = OMIT
  note: Annotated[ZString, trim(), max_len(500)] | None = None


class CancelForecastRowInput(ZodModel):
  """The row by its id, or by external_source and external_id."""

  cash_forecast_row_id: Uuid = OMIT
  external_source: _ExternalSource = OMIT
  external_id: _ExternalId = OMIT

  @zod_refine
  def _named_one_way(self) -> Any:
    ctx = RefineCtx()
    by_key = self.external_source is not None or self.external_id is not None
    if by_key if self.cash_forecast_row_id else not (self.external_source and self.external_id):
      ctx.add("Name the row by cash_forecast_row_id, or by external_source and external_id together.", ["cash_forecast_row_id"])
    ctx.done()
    return self


def _view(row: Mapping[str, Any]) -> dict[str, Any]:
  return pg_row({**row, "amount": round_ore(row["amount"])})


class ForecastRowRepository:
  def __init__(self, session: AsyncSession, company_id: UUID) -> None:
    self.session = session
    self.company_id = company_id

  async def page(self, asked: ListForecastRowsInput) -> tuple[list[dict[str, Any]], int]:
    where = [CashForecastRow.company_id == self.company_id]
    if asked.status:
      where.append(CashForecastRow.status == asked.status)
    if asked.from_:
      where.append(CashForecastRow.expected_date >= func.to_date(asked.from_, "YYYY-MM-DD"))
    if asked.to:
      where.append(CashForecastRow.expected_date <= func.to_date(asked.to, "YYYY-MM-DD"))
    if asked.external_source:
      where.append(CashForecastRow.external_source == asked.external_source)
    query = select(*_COLUMNS).where(*where).order_by(CashForecastRow.expected_date, CashForecastRow.id)
    rows = await self.session.execute(query.limit(100 if asked.limit is None else asked.limit).offset(asked.offset or 0))
    total = await self.session.scalar(select(func.count()).select_from(CashForecastRow).where(*where))
    return [_view(row) for row in rows.mappings()], total or 0

  async def add(self, **values: Any) -> dict[str, Any]:
    async with self.session.begin_nested():
      row = await self.session.execute(insert(CashForecastRow).values(company_id=self.company_id, **values).returning(*_COLUMNS))
      return _view(row.mappings().one())

  async def named(self, asked: CancelForecastRowInput) -> dict[str, Any] | None:
    query = select(*_COLUMNS).where(CashForecastRow.company_id == self.company_id)
    if asked.cash_forecast_row_id:
      query = query.where(CashForecastRow.id == UUID(asked.cash_forecast_row_id))
    else:
      query = query.where(CashForecastRow.external_source == asked.external_source, CashForecastRow.external_id == asked.external_id)
    row = (await self.session.execute(query)).mappings().one_or_none()
    return _view(row) if row is not None else None

  async def cancel_open(self, row_id: str) -> dict[str, Any] | None:
    """Compare-and-set on open: a row realised meanwhile is not cancelled."""
    statement = (
      update(CashForecastRow)
      .where(CashForecastRow.company_id == self.company_id, CashForecastRow.id == UUID(row_id), CashForecastRow.status == CashForecastRowStatus.OPEN)
      .values(status=CashForecastRowStatus.CANCELLED)
      .returning(*_COLUMNS)
    )
    async with self.session.begin_nested():
      row = (await self.session.execute(statement.execution_options(synchronize_session=False))).mappings().one_or_none()
    return _view(row) if row is not None else None


def _write_failed(error: DBAPIError) -> OperationOutcome:
  code = {"23505": "CASH_FORECAST_ROWS_CONFLICT", "23503": "CASH_FORECAST_ROW_REFERENCE_NOT_FOUND"}.get(pg_error_code(error) or "")
  return OperationOutcome(ok=False, code=code or "CASH_FORECAST_ROWS_WRITE_FAILED", details={"reason": pg_error_message(error)})


async def list_forecast_rows(ctx: OperationContext, input_: ListForecastRowsInput) -> OperationOutcome:
  """listForecastRows: `{rows, total}`, by expected date, 100 a page by default."""
  try:
    async with ctx.session.begin_nested():
      rows, total = await ForecastRowRepository(ctx.session, ctx.company_id).page(input_)
  except DBAPIError as error:
    return OperationOutcome(ok=False, code="CASH_FORECAST_ROWS_READ_FAILED", details={"reason": pg_error_message(error)})
  return OperationOutcome(ok=True, data={"rows": rows, "total": total})


async def create_manual_forecast_row(ctx: OperationContext, input_: CreateManualForecastRowInput) -> OperationOutcome:
  """createManualForecastRow: a row a person types in: source manual and no outside key, so no upsert ever names it."""
  try:
    row = await ForecastRowRepository(ctx.session, ctx.company_id).add(
      expected_date=func.to_date(input_.expected_date, "YYYY-MM-DD"),
      amount=round_ore(input_.amount),
      direction=input_.direction,
      category=input_.category,
      confidence=input_.confidence or "likely",
      note=input_.note or None,
      source="manual",
      created_by=ctx.user_id,
    )
  except DBAPIError as error:
    return _write_failed(error)
  ctx.log.info("cash forecast row added", cashForecastRowId=row["cash_forecast_row_id"])
  return OperationOutcome(ok=True, data={"row": row}, created=True)


async def cancel_forecast_row(ctx: OperationContext, input_: CancelForecastRowInput, *, dry_run: bool) -> OperationOutcome:
  """cancelForecastRow: cancelling twice is once; a realised or superseded row cannot be cancelled."""
  repository = ForecastRowRepository(ctx.session, ctx.company_id)
  row = await repository.named(input_)
  if row is None:
    return OperationOutcome(ok=False, code="CASH_FORECAST_ROW_NOT_FOUND")
  row_id = row["cash_forecast_row_id"]
  if row["status"] == "cancelled":
    return OperationOutcome(ok=True, dry_run=True, preview={"row": row, "changes": False}) if dry_run else OperationOutcome(ok=True, data={"row": row})
  if row["status"] != "open":
    return OperationOutcome(ok=False, code="CASH_FORECAST_ROW_NOT_OPEN", details={"cash_forecast_row_id": row_id, "status": row["status"]})
  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={"row": {**row, "status": "cancelled"}, "changes": True})
  try:
    cancelled = await repository.cancel_open(row_id)
  except DBAPIError as error:
    return _write_failed(error)
  if cancelled is None:
    return OperationOutcome(ok=False, code="CASH_FORECAST_ROW_NOT_OPEN", details={"cash_forecast_row_id": row_id})
  ctx.log.info("cash forecast row cancelled", cashForecastRowId=row_id)
  return OperationOutcome(ok=True, data={"row": cancelled})


async def upsert_cash_forecast_rows(session: Any, company_id: UUID, source: str, created_by: UUID | None, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """Insert or update forecast rows by (company_id, external_source, external_id) in one statement and answer the
  rows written. A new row takes `source`, confidence 'likely' when none is given, and created_by = the session's user
  when there is one, else `created_by`; an update leaves source and created_by alone, and a row no longer open is
  left as it is (and not answered). The write carries Accounted's RLS INSERT/UPDATE policies: only a writing member
  of the active company (a viewer, or another company than the active one, is refused)."""
  raise PortStub("supabase/migrations/20261031121500_cash_forecast_rows.sql:upsert_cash_forecast_rows")
