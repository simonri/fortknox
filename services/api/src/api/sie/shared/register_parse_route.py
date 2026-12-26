"""What the register parse routes share (port of src/lib/import/shared/register-parse-route.ts): customers, suppliers and
articles take one file, read it, mark the rows the company already has, and answer the same shape."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile
from starlette.responses import Response

from api.bookkeeping.rows import pg_value
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.js_json import json_parse
from api.common.route_context import RouteContext
from api.salary.js_format import js_to_fixed
from api.sie.shared.workbook_reader import UnreadableWorkbookError

REGISTER_IMPORT_EXTENSIONS = (".xlsx", ".xls", ".csv", ".ods")
REGISTER_IMPORT_MAX_FILE_SIZE = 10 * 1024 * 1024


def size_mb(size: int) -> float:
  """`+(size / 1024 / 1024).toFixed(1)`."""
  return float(js_to_fixed(size / 1024 / 1024, 1))


@dataclass(frozen=True, slots=True)
class RegisterParser:
  """One register's parser: `register` names it in the failure log line, `validate_overrides` checks the client's column
  mapping before it drives the parser (None refuses it), and `annotate` marks each row that matches a record the company
  has, with the matcher the execute step uses, answering the rows and how many matched."""

  register: str
  parse: Callable[[bytes, str, Any], Mapping[str, Any]]
  annotate: Callable[[RouteContext, Sequence[Any]], Awaitable[tuple[list[dict[str, Any]], int]]]
  validate_overrides: Callable[[Any], dict[str, Any] | None] | None = None


async def register_parse_response(request: Request, ctx: RouteContext, parser: RegisterParser) -> Response:
  """registerParseRoute's handler."""
  form = await request.form()
  file, raw_overrides = form.get("file"), form.get("column_overrides")
  if not isinstance(file, UploadFile):
    return error_response_from_code("REG_IMPORT_NO_FILE", ctx.log, request_id=ctx.request_id)

  data = await file.read()
  filename = file.filename or ""
  if len(data) > REGISTER_IMPORT_MAX_FILE_SIZE:
    return error_response_from_code("REG_IMPORT_FILE_TOO_LARGE", ctx.log, request_id=ctx.request_id, details={"sizeMb": size_mb(len(data))})
  extension = "." + filename.split(".")[-1].lower()
  if extension not in REGISTER_IMPORT_EXTENSIONS:
    details = {"extension": extension, "allowed": list(REGISTER_IMPORT_EXTENSIONS)}
    return error_response_from_code("REG_IMPORT_INVALID_FORMAT", ctx.log, request_id=ctx.request_id, details=details)

  log = ctx.log.bind(filename=filename, sizeBytes=len(data))

  overrides: Any = None
  if isinstance(raw_overrides, str) and raw_overrides:
    try:
      overrides = json_parse(raw_overrides)
    except ValueError:
      return error_response_from_code("REG_IMPORT_INVALID_COLUMN_OVERRIDES", log, request_id=ctx.request_id)
    if parser.validate_overrides is not None:
      overrides = parser.validate_overrides(overrides)
      if overrides is None:
        return error_response_from_code("REG_IMPORT_INVALID_COLUMN_OVERRIDES", log, request_id=ctx.request_id)

  try:
    parsed = parser.parse(data, filename, overrides)
    rows, duplicate_count = await parser.annotate(ctx, parsed["rows"])
  except UnreadableWorkbookError as err:
    # The file's problem: the refusal the error names (400), not a server fault.
    return error_response(err, log, request_id=ctx.request_id)
  except Exception as err:
    log.error(f"{parser.register} import parse failed", error=str(err), errorClass=type(err).__name__)  # noqa: TRY400
    return error_response_from_code("REG_IMPORT_PARSE_FAILED", log, request_id=ctx.request_id, details={"reason": get_error_message(err)})

  result = {
    "filename": parsed["filename"],
    "sheet_name": parsed["sheet_name"],
    "total_rows": len(rows),
    "detected_columns": parsed["detected_columns"],
    "headers": parsed["headers"],
    "preview_rows": parsed["preview_rows"],
    "rows": pg_value(rows),
    "duplicate_count": duplicate_count,
    "warnings": parsed["warnings"],
  }
  return JSONResponse({"data": result})
