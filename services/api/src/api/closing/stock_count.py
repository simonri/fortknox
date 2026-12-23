"""The year-end stock count (inventeringslista, LIV 1955:257): the register, its signing and the lagerförändring booking
(src/lib/bokslut/stock-count/{register,signing,booking,pdf,schemas,errors,route-errors}.ts).

Stub (PLAN 4.10) for the inventory-counts routes of bookkeeping.api.13: the closing module ports the files. The body
schemas, the refusal type with its responses and the PDF's filename are owner-value stubs (RULINGS ruling 1), pinned to
the TS by tests/parity/bookkeeping/test_parity_bookkeeping_api13.py; every service function raises PortStub.
"""

from typing import Annotated, Any
from uuid import UUID

from pydantic import ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.common.api_schemas._shared import one_of
from api.common.errors import error_response_from_code
from api.common.invariants.zod import IsoDateSchema
from api.common.js_error import UNDEFINED
from api.common.port_stub import PortStub
from api.common.zod import ZMoney, ZNumber, ZodModel, ZString, gte, lte, max_len, min_len, trim, uuid
from api.common.zod import email as zod_email

STOCK_CATEGORIES: tuple[str, ...] = ("raw_materials", "supplies", "work_in_progress", "finished_goods", "goods_for_resale")

# At most this many rows on one list (the PDF and the booking stay quick).
STOCK_COUNT_MAX_ROWS = 5000


class StockCountRowSchema(ZodModel):
  description: Annotated[ZString, trim(), min_len(1), max_len(300)]
  article_id: Annotated[ZString, uuid()] | None = None
  category: Annotated[str, one_of(STOCK_CATEGORIES, 'Invalid option: expected one of "' + '"|"'.join(STOCK_CATEGORIES) + '"', "invalid_value")] = (
    "goods_for_resale"
  )
  unit: Annotated[ZString, trim(), max_len(20)] | None = None
  quantity: Annotated[ZNumber, gte(0), lte(1_000_000_000)]
  unit_cost: Annotated[ZMoney, gte(0), lte(1_000_000_000)]
  write_down_percent: Annotated[ZNumber, gte(0), lte(100)] = 0


class SaveStockCountSchema(ZodModel):
  """A new or changed draft count: its dates, notes and every row (the rows replace the old ones)."""

  model_config = ConfigDict(extra="forbid")

  fiscal_period_id: Annotated[ZString, uuid()]
  count_date: IsoDateSchema
  roll_forward_note: Annotated[ZString, trim(), max_len(4000)] | None = None
  note: Annotated[ZString, trim(), max_len(2000)] | None = None
  rows: Annotated[list[StockCountRowSchema], max_len(STOCK_COUNT_MAX_ROWS)]


class SignStockCountSchema(ZodModel):
  """Signed by hand: the name and day on the paper list, optionally with its scan."""

  signer_name: Annotated[ZString, trim(), min_len(1), max_len(200)]
  signed_on: IsoDateSchema


class BankIdStockCountSchema(ZodModel):
  signer_name: Annotated[ZString, trim(), min_len(1), max_len(200)]
  email: Annotated[ZString, trim(), zod_email(), max_len(254)] | None = None


class StockCountError(Exception):
  """A refusal of the stock count with its structured-error code (STOCK_COUNT_*)."""

  def __init__(self, code: str, details: dict[str, Any] | None = None) -> None:
    super().__init__(code)
    self.code = code
    self.details = details


def stock_count_error_response(err: StockCountError, log: Any, request_id: str) -> Response:
  """stockCountErrorResponse: a stock count refusal as its structured error response."""
  return error_response_from_code(err.code, log, request_id=request_id, details=err.details if err.details is not None else UNDEFINED)


def stock_count_disabled_response(log: Any, request_id: str) -> Response:
  """stockCountDisabledResponse: the answer while the stock count is off for the company (BOLAGET_COMPANY_IDS)."""
  return error_response_from_code("STOCK_COUNT_DISABLED", log, request_id=request_id)


def stock_count_pdf_filename(balance_date: str) -> str:
  return f"Inventeringslista_{balance_date}.pdf"


async def list_stock_counts(session: AsyncSession, company_id: UUID, *, fiscal_period_id: str | None = None) -> list[dict[str, Any]]:
  raise PortStub("src/lib/bokslut/stock-count/register.ts:listStockCounts")


async def create_stock_count(session: AsyncSession, company_id: UUID, user_id: UUID, input_: dict[str, Any]) -> dict[str, Any]:
  raise PortStub("src/lib/bokslut/stock-count/register.ts:createStockCount")


async def update_stock_count(session: AsyncSession, company_id: UUID, count_id: str, input_: dict[str, Any]) -> dict[str, Any]:
  raise PortStub("src/lib/bokslut/stock-count/register.ts:updateStockCount")


async def delete_stock_count(session: AsyncSession, company_id: UUID, count_id: str) -> None:
  raise PortStub("src/lib/bokslut/stock-count/register.ts:deleteStockCount")


async def get_stock_count(session: AsyncSession, company_id: UUID, user_id: UUID, count_id: str) -> dict[str, Any]:
  """signing.ts getStockCount: the count with its rows and totals, in step with its BankID signing."""
  raise PortStub("src/lib/bokslut/stock-count/signing.ts:getStockCount")


async def preview_stock_count_booking(session: AsyncSession, company_id: UUID, count_id: str, *, record: dict[str, Any] | None = None) -> dict[str, Any]:
  raise PortStub("src/lib/bokslut/stock-count/booking.ts:previewStockCountBooking")


async def book_stock_count(session: AsyncSession, company_id: UUID, user_id: UUID, count_id: str) -> dict[str, Any]:
  """bookStockCount: `{count, entry, preview}`; entry is None when the ledger already holds the counted value."""
  raise PortStub("src/lib/bokslut/stock-count/booking.ts:bookStockCount")


async def sign_stock_count_manually(session: AsyncSession, company_id: UUID, user_id: UUID, count_id: str, input_: dict[str, Any]) -> dict[str, Any]:
  """signStockCountManually: `input_` is {signer_name, signed_on, file: {name, buffer, type} | None}."""
  raise PortStub("src/lib/bokslut/stock-count/signing.ts:signStockCountManually")


async def request_stock_count_bankid_signature(ctx: Any, count_id: str, input_: dict[str, Any]) -> Any:
  """requestStockCountBankIdSignature: an OperationOutcome; `ctx` an OperationContext, `input_` {signer_name, email}."""
  raise PortStub("src/lib/bokslut/stock-count/signing.ts:requestStockCountBankIdSignature")


async def render_stock_count_pdf_for(session: AsyncSession, company_id: UUID, count: dict[str, Any]) -> bytes:
  raise PortStub("src/lib/bokslut/stock-count/signing.ts:renderStockCountPdfFor")
