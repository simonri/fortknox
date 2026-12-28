"""Resolving a measure's dimension against the company's books (port of src/lib/measures/params.ts): which fiscal period,
which dates, which momsperiod. Every rule refuses with a typed MeasureRefusal and a Swedish sentence rather than guessing:
a parameter the measure does not take, a period that does not exist and a range outside its fiscal year all stop before
any figure is read.

The validators are the reports' own (parse_report_date_range, parse_ledger_as_of_date), so a measure accepts exactly what
its report accepts."""

from collections.abc import Mapping
from datetime import date
from typing import Any, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import QueryParams

from api.common.dates import today_iso_stockholm
from api.common.db_error import db_error
from api.reports.date_range import DateRangeError, parse_report_date_range
from api.reports.ledger_as_of import parse_ledger_as_of_date
from api.reports.measures.types import (
  DIMENSION_PARAMS,
  MEASURE_PARAM_KEYS,
  AnyMeasureDefinition,
  AsOfScope,
  MeasureContext,
  MeasureFiscalPeriod,
  MeasureParams,
  MeasureRefusal,
  PeriodScope,
  ResolvedScope,
  VatPeriodScope,
)

_PERIOD_COLUMNS = "id::text AS id, name, period_start::text AS period_start, period_end::text AS period_end"
_LAST_VAT_PERIOD = {"monthly": 12, "quarterly": 4}


async def _fiscal_period(session: AsyncSession, where: str, params: Mapping[str, Any], failed: str) -> MeasureFiscalPeriod | None:
  statement = text(f"SELECT {_PERIOD_COLUMNS} FROM fiscal_periods WHERE company_id = CAST(:c AS uuid) AND {where}")
  try:
    row = (await session.execute(statement, dict(params))).mappings().first()
  except DBAPIError as error:
    raise db_error(error, failed) from error
  return cast(MeasureFiscalPeriod, dict(row)) if row else None


async def fiscal_period_containing(session: AsyncSession, company_id: UUID | str, on: str) -> MeasureFiscalPeriod | None:
  """fiscalPeriodContaining: the fiscal period that contains `on`, or None. Raises on a failed read. Overlapping periods
  are prevented by an exclusion constraint; LIMIT 1 is defensive."""
  where = "period_start <= :on AND period_end >= :on ORDER BY period_start DESC LIMIT 1"
  return await _fiscal_period(session, where, {"c": str(company_id), "on": date.fromisoformat(on)}, "fiscal period lookup failed")


async def require_fiscal_period_containing(ctx: MeasureContext, on: str) -> MeasureFiscalPeriod:
  period = await fiscal_period_containing(ctx.session, ctx.company_id, on)
  if period is None:
    raise MeasureRefusal(
      "MEASURE_PERIOD_NOT_FOUND",
      f"Inget räkenskapsår i bokföringen omfattar {on}. Ange ett datum inom ett räkenskapsår, eller period_id för det räkenskapsår som avses.",
      {"date": on},
    )
  return period


async def _fiscal_period_by_id(ctx: MeasureContext, period_id: str) -> MeasureFiscalPeriod:
  period = await _fiscal_period(ctx.session, "id = CAST(:id AS uuid)", {"c": str(ctx.company_id), "id": period_id}, "fiscal period read failed")
  if period is None:
    raise MeasureRefusal(
      "MEASURE_PERIOD_NOT_FOUND",
      "Räkenskapsåret finns inte i bolagets bokföring. Hämta giltiga period_id med räkenskapsårslistan.",
      {"period_id": period_id},
    )
  return period


def assert_accepted_params(measure: AnyMeasureDefinition, params: MeasureParams) -> None:
  """Refuses a parameter the measure's dimension does not take. Ignoring it would answer another question than the one
  asked: as_of_date on a period figure, or a date range on a balance."""
  accepted = DIMENSION_PARAMS[measure.dimension]
  refused = [key for key in MEASURE_PARAM_KEYS if params.get(key) is not None and key not in accepted]
  if refused:
    raise MeasureRefusal(
      "MEASURE_PARAMETER_NOT_ACCEPTED",
      f"{measure.name_sv} tar inte {', '.join(refused)}. Giltiga parametrar: {', '.join(accepted)}.",
      {"measure_id": measure.id, "refused": refused, "accepted": list(accepted)},
    )


async def resolve_scope(ctx: MeasureContext, measure: AnyMeasureDefinition, params: MeasureParams, today: str | None = None) -> ResolvedScope:
  """resolveScope: the dimension the measure is measured over, resolved and validated. `today` is the Stockholm calendar
  date."""
  assert_accepted_params(measure, params)
  today = today or today_iso_stockholm()
  if measure.dimension == "period":
    return await _period_scope(ctx, params, today)
  if measure.dimension == "as_of":
    return _as_of_scope(params, today)
  return await _vat_period_scope(ctx, measure, params)


async def _period_scope(ctx: MeasureContext, params: MeasureParams, today: str) -> PeriodScope:
  from_date, to_date = params.get("from_date"), params.get("to_date")
  if period_id := params.get("period_id"):
    fiscal_period = await _fiscal_period_by_id(ctx, period_id)
  else:
    given = from_date if from_date is not None else to_date
    fiscal_period = await require_fiscal_period_containing(ctx, today if given is None else given)
  sent = {name: value for name, value in (("from_date", from_date), ("to_date", to_date)) if value is not None}
  try:
    checked = parse_report_date_range(QueryParams(sent), {"period_start": fiscal_period["period_start"], "period_end": fiscal_period["period_end"]})
  except DateRangeError as error:
    bounds = {"period_start": fiscal_period["period_start"], "period_end": fiscal_period["period_end"]}
    raise MeasureRefusal("MEASURE_RANGE_INVALID", str(error), bounds) from None
  return PeriodScope(fiscal_period, checked.from_date, checked.to_date)


def _as_of_scope(params: MeasureParams, today: str) -> AsOfScope:
  parsed = parse_ledger_as_of_date(params.get("as_of_date"))
  if not parsed["ok"]:
    raise MeasureRefusal("MEASURE_RANGE_INVALID", f"as_of_date: {parsed['messageSv']}", {"field": "as_of_date"})
  # Today is the live state the screens show: the ledgers then read the stored open-invoice state, as with no date at all.
  as_of = parsed["asOfDate"] or today
  return AsOfScope(as_of, live=as_of == today)


async def _vat_period_scope(ctx: MeasureContext, measure: AnyMeasureDefinition, params: MeasureParams) -> VatPeriodScope:
  period_type, year, period, period_id = (params.get("period_type"), params.get("year"), params.get("period"), params.get("period_id"))
  if period_type is None or year is None or period is None:
    raise MeasureRefusal(
      "MEASURE_PERIOD_REQUIRED",
      f"{measure.name_sv} gäller en momsperiod: ange period_type (monthly, quarterly eller yearly), year och period.",
      {"measure_id": measure.id, "required": ["period_type", "year", "period"]},
    )
  last = _LAST_VAT_PERIOD.get(period_type, 1)
  if not isinstance(period, int) or not 1 <= period <= last:
    raise MeasureRefusal("MEASURE_RANGE_INVALID", f"period måste vara 1-{last} för {period_type}.", {"field": "period", "max": last})
  if period_id is not None:
    if period_type != "yearly":
      raise MeasureRefusal(
        "MEASURE_PARAMETER_NOT_ACCEPTED",
        "period_id gäller bara helårsmoms (period_type yearly): månads- och kvartalsmoms följer kalendern.",
        {"measure_id": measure.id, "refused": ["period_id"]},
      )
    await _fiscal_period_by_id(ctx, period_id)
  return VatPeriodScope(period_type, year, period, period_id)


def scope_params(scope: ResolvedScope) -> dict[str, Any]:
  """scopeParams: the parameters that pin a resolved scope, for the explain handle: the same figure on a later call."""
  if isinstance(scope, PeriodScope):
    pinned: dict[str, Any] = {"period_id": scope.fiscal_period["id"], "from_date": scope.from_date, "to_date": scope.to_date}
  elif isinstance(scope, AsOfScope):
    pinned = {"as_of_date": scope.as_of}
  else:
    pinned = {"period_type": scope.period_type, "year": scope.year, "period": scope.period, "period_id": scope.fiscal_period_id}
  return {key: value for key, value in pinned.items() if value is not None}
