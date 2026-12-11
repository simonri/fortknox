"""GET /currency/rate (port of src/app/api/currency/rate/route.ts, ledger.api.01): a Riksbanken rate for a foreign
currency on a day, through the shared exchange_rates cache.

Riksbanken's open API is IP rate-limited: the sandbox guard keeps demo traffic from eating that budget (the route
context already refuses sessions without an active company). No Riksbanken traffic happens until the guard has
resolved false, and only on a cache miss.
"""

import re

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.dates import today_iso_stockholm
from api.common.format import _civil_from_days, _days_from_civil
from api.common.route_context import RouteContext, with_route_context
from api.common.shared_types import FOREIGN_CURRENCIES
from api.currency import riksbanken
from api.onboarding import service as onboarding

router = APIRouter(tags=["currency"])

_DAY = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")


def js_date_only(value: str) -> str | None:
  """`new Date('YYYY-MM-DD').toISOString().split('T')[0]`, or None for an Invalid Date. V8 takes any month 1-12 and
  day 1-31 and rolls an overflowing day into the next month ('2025-02-30' is 2025-03-02)."""
  match = _DAY.fullmatch(value)
  if not match:
    return None
  year, month, day = (int(part) for part in match.groups())
  if not (1 <= month <= 12 and 1 <= day <= 31):
    return None
  return riksbanken.iso_day(*_civil_from_days(_days_from_civil(year, month - 1, 1) + day - 1))


def _error(message: str, status_code: int) -> JSONResponse:
  return JSONResponse({"error": message}, status_code=status_code)


@router.get("/currency/rate", summary="A Riksbanken exchange rate", response_model=None)
@with_route_context("currency.rate")
async def currency_rate(request: Request, ctx: RouteContext) -> Response:
  currency = request.query_params.get("currency")
  date_str = request.query_params.get("date")

  if not currency or currency not in FOREIGN_CURRENCIES:
    return _error("Invalid currency", 400)

  # Malformed dates are refused up front: an Invalid Date would otherwise reach Riksbanken as "NaN-NaN-NaN".
  if date_str and not _DAY.fullmatch(date_str):
    return _error("Invalid date (expected YYYY-MM-DD)", 400)
  day = js_date_only(date_str) if date_str else None
  # The regex accepts shapes like 2025-13-45 that still parse to an Invalid Date.
  if date_str and day is None:
    return _error("Invalid date (expected YYYY-MM-DD)", 400)

  # The same cache key fetch_exchange_rate computes (riksbanken.ts exchangeRateDate): without a date, the Swedish day.
  formatted_date = day or today_iso_stockholm()
  blocked = await onboarding.guard_sandbox(ctx.session, ctx.company_id)
  cached = await riksbanken.read_cached_rate(ctx.session, currency, formatted_date)
  if blocked:
    return blocked

  rate = cached or await riksbanken.fetch_exchange_rate(currency, day, ctx.session)
  if not rate:
    return _error("Could not fetch exchange rate", 502)
  return JSONResponse(jsonable_encoder({"data": rate}))
