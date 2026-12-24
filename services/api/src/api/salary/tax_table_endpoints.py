"""Skatteverket tax table routes (ports of src/app/api/salary/tax-tables/{kommuner,status}/route.ts, salary.api.02):

GET /salary/tax-tables/kommuner?year=   every municipality with its derived skattetabell (29-42), sorted in Swedish
                                        order, cached in-process per year (the mapping changes once a year)
GET /salary/tax-tables/status?year=     whether Skatteverket's open data API is reachable (the settings page)

The year is read as parseInt reads it; a NaN travels on as the TS's did (JSON null in the
answer, "NaN" in a message).
"""

from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from starlette.responses import Response

from api.common.dates import stockholm_year_month
from api.common.error_messages import get_error_message
from api.common.observability.redact import iso_string
from api.common.route_context import RouteContext, with_route_context
from api.documents.js_number import js_parse_int
from api.parties.collation import sv_key
from api.salary import tax_tables
from api.salary.payment_endpoints import js_json
from api.salary.router import router


class _JsNaN(float):
  """parseInt's NaN: a float NaN that prints as JS prints it, in a URL or a template literal."""

  def __new__(cls) -> "_JsNaN":
    return super().__new__(cls, "nan")

  def __str__(self) -> str:
    return "NaN"

  def __repr__(self) -> str:
    return "NaN"

  def __format__(self, spec: str) -> str:
    return "NaN"


def _parse_int(raw: str) -> Any:
  parsed = js_parse_int(raw)
  return _JsNaN() if parsed is None else parsed


def _now() -> datetime:
  return datetime.now(UTC)


def _current_year() -> int:
  return stockholm_year_month(_now())["year"]


_kommun_cache: dict[int, list[dict[str, Any]]] = {}


@router.get("/salary/tax-tables/kommuner", summary="Municipalities with their tax table numbers", response_model=None)
@with_route_context("salary.tax_tables.kommuner")
async def kommuner(request: Request, ctx: RouteContext) -> Response:
  # A non-numeric or out-of-range year would reach Skatteverket as 'år': 'NaN' and stick a NaN key in the cache for
  # the process lifetime: it is clamped to a sane window, the current year otherwise.
  parsed = js_parse_int(request.query_params.get("year") or "")
  year = parsed if parsed is not None and 2000 <= parsed <= 2100 else _current_year()

  kommun_list = _kommun_cache.get(year)
  if kommun_list is None:
    fetched = await tax_tables.fetch_kommun_tax_rates(year)
    # localeCompare(..., 'sv'): Å, Ä, Ö after Z, in that order.
    key = await sv_key((k["kommun"] for k in fetched), ctx.session)
    fetched.sort(key=lambda k: key(k["kommun"]))
    kommun_list = fetched
    _kommun_cache[year] = fetched
  return js_json({"data": {"year": year, "kommuner": kommun_list}})


@router.get("/salary/tax-tables/status", summary="Whether Skatteverket's tax table API is reachable", response_model=None)
@with_route_context("salary.tax_tables.status")
async def status(request: Request, ctx: RouteContext) -> Response:
  year = _parse_int(request.query_params.get("year") or str(_current_year()))
  try:
    result = await tax_tables.fetch_tax_table_rates(year, 30, 1)
  except tax_tables.TaxTableUnavailableError as err:
    return js_json(
      {
        "data": {
          "year": year,
          "source": "unavailable",
          "reachable": False,
          "checkedAt": iso_string(datetime.now(UTC)),
          "message": get_error_message(err),
        }
      }
    )
  return js_json({"data": {"year": year, "source": result["source"], "reachable": result["source"] == "api", "checkedAt": iso_string(datetime.now(UTC))}})
