"""Forecast rows (cash_forecast_rows): money a person or another system expects in or out (port of src/lib/forecast/rows.ts): list
them, upsert a batch by the caller's own key, add a person's, cancel one. The rules every door shares.

Not bookkeeping: a row never reaches a verifikat, so API and MCP callers write directly under forecast:write. Still:

  - an upsert names each row by (external_source, external_id), so sending the same batch twice changes nothing the second time;
  - an upsert changes only open rows: a row that is realised, superseded or cancelled stays as it is and is reported as skipped, so a system
    that keeps sending a booking a person cancelled does not bring it back;
  - a row is cancelled by status, never deleted;
  - an invoice, supplier invoice or dimension value a row points at must be the company's (the database refuses it too:
    cash_forecast_rows_same_company)."""

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy import ARRAY, Text, any_, func, insert, literal, select, tuple_, update
from sqlalchemy import Uuid as PgUuid
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.common.api_schemas._shared import IsoDate, Uuid
from api.common.db.context import current_db_context
from api.common.zod import OMIT, RefineCtx, ZCoerceInt, ZMoney, ZodModel, ZString, gt, gte, lte, max_len, min_len, trim, zod_refine
from api.companies.permissions import caller_can_write_company
from api.models.invoicing import Invoice
from api.models.ledger import DimensionValue
from api.models.platform import CashForecastRow, CashForecastRowStatus
from api.models.purchasing import SupplierInvoice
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

_UPDATED = ("expected_date", "amount", "direction", "category", "confidence", "note", "dimension_value_id", "invoice_id", "supplier_invoice_id")
"""What an upsert changes on a row that exists: source and created_by are the first write's."""

_REFERENCES = {"invoice_id": Invoice, "supplier_invoice_id": SupplierInvoice, "dimension_value_id": DimensionValue}

MAX_UPSERT_BATCH = 500


class ListForecastRowsInput(ZodModel):
  status: ForecastRowStatus = OMIT
  # First and last expected date, inclusive.
  from_: IsoDate = OMIT
  to: IsoDate = OMIT
  external_source: _ExternalSource = OMIT
  limit: Annotated[ZCoerceInt, gte(1), lte(500)] = OMIT
  offset: Annotated[ZCoerceInt, gte(0)] = OMIT


class ForecastRowInput(ZodModel):
  external_source: Annotated[
    _ExternalSource, Field(description='The system the row comes from, e.g. "boom" for a property management system. With external_id it names the row.')
  ]
  external_id: Annotated[_ExternalId, Field(description="The row's id in that system. Sending it again updates the row.")]
  expected_date: Annotated[IsoDate, Field(description="YYYY-MM-DD the money is expected in or out.")]
  amount: Annotated[ZMoney, gt(0), lte(1_000_000_000), Field(description="SEK, positive; direction says which way.")]
  direction: Literal["in", "out"]
  category: ForecastRowCategory
  confidence: Annotated[ForecastRowConfidence, Field(description="Default likely.")] = OMIT
  note: Annotated[ZString, trim(), max_len(500)] | None = None
  dimension_value_id: Annotated[Uuid | None, Field(description="A kostnadsställe or projekt value (GET /dimensions).")] = None
  invoice_id: Annotated[Uuid | None, Field(description="The customer invoice this row anticipates: once linked, the invoice counts and the row does not.")] = (
    None
  )
  supplier_invoice_id: Annotated[
    Uuid | None, Field(description="The supplier invoice this row anticipates: once linked, the invoice counts and the row does not.")
  ] = None


class UpsertForecastRowsInput(ZodModel):
  rows: Annotated[list[ForecastRowInput], min_len(1), max_len(MAX_UPSERT_BATCH)]
  source: Annotated[
    Literal["api", "mcp", "pms"],
    Field(description="Who writes the rows. Default: the door called (api over REST, mcp over MCP). pms: a property management system."),
  ] = OMIT

  @zod_refine
  def _each_row_once_for_one_invoice(self) -> Any:
    ctx = RefineCtx()
    seen: set[tuple[str, str]] = set()
    for index, row in enumerate(self.rows):
      if row.invoice_id and row.supplier_invoice_id:
        ctx.add("A row anticipates one invoice: send invoice_id or supplier_invoice_id, not both.", ["rows", index, "supplier_invoice_id"])
      key = (row.external_source, row.external_id)
      if key in seen:
        ctx.add("The same external_source and external_id appear twice in the batch.", ["rows", index, "external_id"])
      seen.add(key)
    ctx.done()
    return self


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

  async def own_ids(self, model: type[Invoice | SupplierInvoice | DimensionValue], ids: Sequence[str]) -> set[UUID]:
    wanted = literal([UUID(id_) for id_ in ids], ARRAY(PgUuid))
    return set(await self.session.scalars(select(model.id).where(model.company_id == self.company_id, model.id == any_(wanted))))

  async def by_outside_key(self, keys: Sequence[tuple[str, str]]) -> dict[tuple[str, str], dict[str, Any]]:
    row = CashForecastRow
    sources, ids = (literal(list(column), ARRAY(Text)) for column in zip(*keys, strict=True))
    wanted = select(func.unnest(sources), func.unnest(ids))
    query = select(row.id.label("cash_forecast_row_id"), row.external_source, row.external_id, row.status).where(
      row.company_id == self.company_id, tuple_(row.external_source, row.external_id).in_(wanted)
    )
    return {(found["external_source"], found["external_id"]): pg_row(found) for found in (await self.session.execute(query)).mappings()}

  async def upsert(self, values: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One statement for the whole batch: an insert per new key, an update per open row, and a row that stopped being open left as it is."""
    statement = pg_insert(CashForecastRow).values(values)
    statement = statement.on_conflict_do_update(
      constraint="cash_forecast_rows_external_key",
      set_={column: statement.excluded[column] for column in _UPDATED},
      where=CashForecastRow.status == CashForecastRowStatus.OPEN,
    ).returning(*_COLUMNS, CashForecastRow.created_by)
    async with self.session.begin_nested():
      return [dict(row) for row in (await self.session.execute(statement)).mappings()]


def _write_failed(error: DBAPIError | RpcError) -> OperationOutcome:
  state, reason = (error.code, error.message) if isinstance(error, RpcError) else (pg_error_code(error), pg_error_message(error))
  code = {"23505": "CASH_FORECAST_ROWS_CONFLICT", "23503": "CASH_FORECAST_ROW_REFERENCE_NOT_FOUND"}.get(state or "")
  return OperationOutcome(ok=False, code=code or "CASH_FORECAST_ROWS_WRITE_FAILED", details={"reason": reason})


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
  try:
    async with ctx.session.begin_nested():
      row = await repository.named(input_)
  except DBAPIError as error:
    return OperationOutcome(ok=False, code="CASH_FORECAST_ROWS_READ_FAILED", details={"reason": pg_error_message(error)})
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


async def _foreign_references(repository: ForecastRowRepository, rows: Sequence[ForecastRowInput]) -> dict[str, list[str]]:
  """Ids in the batch that are not the company's, per kind; empty when every one is."""
  missing: dict[str, list[str]] = {}
  for field, model in _REFERENCES.items():
    ids = dict.fromkeys(id_ for row in rows if (id_ := getattr(row, field)))
    own = await repository.own_ids(model, list(ids)) if ids else set()
    if absent := [id_ for id_ in ids if UUID(id_) not in own]:
      missing[field] = absent
  return missing


def _values(row: ForecastRowInput) -> dict[str, Any]:
  return {
    "external_source": row.external_source,
    "external_id": row.external_id,
    "expected_date": row.expected_date,
    "amount": round_ore(row.amount),
    "direction": row.direction,
    "category": row.category,
    "confidence": row.confidence or "likely",
    "note": row.note,
    "dimension_value_id": row.dimension_value_id,
    "invoice_id": row.invoice_id,
    "supplier_invoice_id": row.supplier_invoice_id,
  }


async def upsert_forecast_rows(
  ctx: OperationContext, input_: UpsertForecastRowsInput, *, dry_run: bool, door: Literal["api", "mcp"] = "api"
) -> OperationOutcome:
  """upsertForecastRows: `{rows, created, updated, skipped}`; `skipped` holds the rows that exist but are no longer open, left as they are.
  `door`: the one called, the rows' source when the batch names none."""
  repository = ForecastRowRepository(ctx.session, ctx.company_id)
  try:
    async with ctx.session.begin_nested():
      if foreign := await _foreign_references(repository, input_.rows):
        return OperationOutcome(ok=False, code="CASH_FORECAST_ROW_REFERENCE_NOT_FOUND", details=foreign)
      # The rows the batch names that exist already.
      existing = await repository.by_outside_key([(row.external_source, row.external_id) for row in input_.rows])
  except DBAPIError as error:
    return OperationOutcome(ok=False, code="CASH_FORECAST_ROWS_READ_FAILED", details={"reason": pg_error_message(error)})

  inserts: list[ForecastRowInput] = []
  updates: list[ForecastRowInput] = []
  skipped: list[dict[str, Any]] = []
  for row in input_.rows:
    found = existing.get((row.external_source, row.external_id))
    if found is None:
      inserts.append(row)
    elif found["status"] == "open":
      updates.append(row)
    else:
      skipped.append(found)

  if dry_run:
    preview = {"would_create": len(inserts), "would_update": len(updates), "skipped": skipped, "rows": [_values(row) for row in input_.rows]}
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  written: list[dict[str, Any]] = []
  if writes := [*inserts, *updates]:
    try:
      written = await upsert_cash_forecast_rows(ctx.session, ctx.company_id, input_.source or door, ctx.user_id, [_values(row) for row in writes])
    except (DBAPIError, RpcError) as error:
      return _write_failed(error)
  ctx.log.info("cash forecast rows upserted", created=len(inserts), updated=len(updates), skipped=len(skipped))
  data = {"rows": [_shown(row) for row in written], "created": len(inserts), "updated": len(updates), "skipped": skipped}
  return OperationOutcome(ok=True, data=data, created=len(inserts) > 0)


def _shown(row: Mapping[str, Any]) -> dict[str, Any]:
  return _view({column.key: row[column.key] for column in _COLUMNS})


async def upsert_cash_forecast_rows(
  session: AsyncSession, company_id: UUID, source: str, created_by: UUID | None, rows: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
  """Port of the upsert_cash_forecast_rows RPC: insert or update forecast rows by (company_id, external_source, external_id) in one statement
  and answer the rows written. A new row takes `source`, confidence 'likely' when none is given, and created_by = the session's user when there
  is one, else `created_by`; an update leaves source and created_by alone, and a row no longer open is left as it is (and not answered).

  Accounted's INSERT and UPDATE policies on the table: a session's user writes only as a writing member of the active company."""
  context = current_db_context(session)
  user_id = context.user_id if context is not None else None
  if user_id is not None and (context.company_id != company_id or not await caller_can_write_company(session, company_id, user_id)):
    raise RpcError('new row violates row-level security policy for table "cash_forecast_rows"', "42501")
  return await ForecastRowRepository(session, company_id).upsert(
    [
      {
        **{column: row.get(column) for column in _UPDATED},
        "external_source": row["external_source"],
        "external_id": row["external_id"],
        "expected_date": date.fromisoformat(row["expected_date"]),
        "confidence": row.get("confidence") or "likely",
        "company_id": company_id,
        "source": source,
        "created_by": user_id or created_by,
      }
      for row in rows
    ]
  )
