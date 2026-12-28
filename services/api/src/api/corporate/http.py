"""What the /bolaget and /commitments route files share: reading the body, the dates and years of a request, and answering
an operation's outcome the way every one of Accounted's routes did."""

import re
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent.service import session_failure_response
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.bookkeeping.rows import pg_value
from api.common.dates import today_iso_stockholm
from api.common.errors import error_response_from_code
from api.common.file_response import file_response
from api.common.invariants.fiscal_year import is_fiscal_year
from api.common.invariants.iso_date import is_sane_date_string
from api.common.route_context import RouteContext
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.corporate.capital.filing_year import owner_tax_opening_year
from api.transactions.search_params import search_param

_PRIVATE = "private, no-store"
# /[^\p{L}\p{N}]+/u: Python's \w is the letters, the numbers and "_".
_NOT_LETTER_OR_DIGIT = re.compile(r"[\W_]+")


def data_response(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse({"data": pg_value(data)}, status_code=status_code)


def refusal(ctx: RouteContext, code: str, details: Any = None) -> Response:
  if details is None:
    return error_response_from_code(code, ctx.log, request_id=ctx.request_id)
  return error_response_from_code(code, ctx.log, request_id=ctx.request_id, details=details)


async def read_body(request: Request, schema: Any) -> dict[str, Any] | Response:
  """The validated body with only the keys the caller sent (and the schema's defaults), or the 400."""
  try:
    return dict(zod_output(await validate_body(request, schema)))
  except ValidationFailed as e:
    return e.response


def outcome_response(outcome: OperationOutcome, ctx: RouteContext, *, status_code: int = 200, warnings: bool = False) -> Response:
  """An operation's outcome: its failure in the error envelope, a dry run's preview, or its data (`warnings`: the route
  answers them beside it, an empty list included)."""
  if not outcome.ok:
    response: Response = session_failure_response(outcome, ctx.log, ctx.request_id)
    return response
  if outcome.dry_run:
    return data_response(outcome.preview)
  body: dict[str, Any] = {"data": pg_value(outcome.data)}
  if warnings:
    body["warnings"] = outcome.warnings or []
  return JSONResponse(body, status_code=status_code)


def is_dry_run(request: Request) -> bool:
  return search_param(request, "dry_run") == "true"


def malformed_as_of(request: Request) -> bool:
  """Whether the ?as_of= of a Bolaget read is there and no date (readAsOf's null, src/app/api/bolaget/as-of.ts)."""
  raw = search_param(request, "as_of")
  return bool(raw) and not is_sane_date_string(raw or "")


def read_as_of(request: Request) -> str | None:
  """The ?as_of= of a Bolaget read, None (today) when absent; `malformed_as_of` is answered first."""
  return search_param(request, "as_of") or None


def parse_income_year(raw: str | None) -> int | None:
  """An inkomstår from a path or query: four digits, 2000-2099 (port of src/app/api/bolaget/owner-tax/year.ts). None when
  malformed."""
  if not raw or not is_fiscal_year(raw):
    return None
  year = int(raw)
  return year if 2000 <= year <= 2099 else None


def read_income_year(request: Request) -> int | None:
  """The ?year= of an owner tax read: when absent, the year the page opens on (last year in January, never a year without
  K10 underlag when an earlier one has it); None when malformed."""
  raw = search_param(request, "year")
  return parse_income_year(raw) if raw else owner_tax_opening_year(today_iso_stockholm())


def safe_name(name: str) -> str:
  """A party's name in a filename: runs of anything but letters and digits become one underscore."""
  return _NOT_LETTER_OR_DIGIT.sub("_", name).strip("_")


def pdf_response(pdf: bytes, filename: str) -> Response:
  return file_response(pdf, filename=filename, content_type="application/pdf", cache_control=_PRIVATE)


def csv_response(text: str, filename: str) -> Response:
  return file_response(text, filename=filename, content_type="text/csv; charset=utf-8", cache_control=_PRIVATE)


def xml_response(outcome: OperationOutcome, ctx: RouteContext) -> Response:
  """A kontrolluppgift file for Skatteverket."""
  if not outcome.ok or outcome.dry_run:
    return outcome_response(outcome, ctx) if not outcome.ok else refusal(ctx, "UNKNOWN_ERROR")
  return file_response(outcome.data["xml"], filename=outcome.data["filename"], content_type="application/xml; charset=utf-8", cache_control=_PRIVATE)
