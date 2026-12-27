"""Refusals of the stock count, each a structured error code (src/lib/bokslut/stock-count/errors.ts and route-errors.ts)."""

from typing import Any, Literal

from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.errors import error_response_from_code
from api.common.js_error import UNDEFINED

type StockCountErrorCode = Literal[
  "STOCK_COUNT_DISABLED",
  "STOCK_COUNT_NOT_FOUND",
  "STOCK_COUNT_NO_PERIOD",
  "STOCK_COUNT_ROLL_FORWARD_REQUIRED",
  "STOCK_COUNT_LOCKED",
  "STOCK_COUNT_SIGNING_PENDING",
  "STOCK_COUNT_EMPTY",
  "STOCK_COUNT_NOT_SIGNED",
  "STOCK_COUNT_ALREADY_BOOKED",
  "STOCK_COUNT_ARTICLE_NOT_FOUND",
  "STOCK_COUNT_FILE_INVALID",
]


class StockCountError(Exception):
  def __init__(self, code: StockCountErrorCode, details: dict[str, Any] | None = None) -> None:
    super().__init__(code)
    self.code = code
    self.details = details


def stock_count_error_from_db(error: DBAPIError) -> StockCountError | None:
  """A trigger refusal (inventory_counts_guard) or the one-booked-count index read back as the same code."""
  message = pg_error_message(error)
  if "INVENTORY_COUNT_NOT_SIGNED" in message:
    return StockCountError("STOCK_COUNT_NOT_SIGNED")
  if "INVENTORY_COUNT_LOCKED" in message:
    return StockCountError("STOCK_COUNT_LOCKED")
  if pg_error_code(error) == "23505" and "inventory_counts_one_booked_per_period" in message:
    return StockCountError("STOCK_COUNT_ALREADY_BOOKED")
  return None


def stock_count_error_response(err: StockCountError, log: Any, request_id: str) -> Response:
  return error_response_from_code(err.code, log, request_id=request_id, details=err.details if err.details is not None else UNDEFINED)


def stock_count_disabled_response(log: Any, request_id: str) -> Response:
  """The answer while the stock count is off for the company (BOLAGET_COMPANY_IDS)."""
  return error_response_from_code("STOCK_COUNT_DISABLED", log, request_id=request_id)
