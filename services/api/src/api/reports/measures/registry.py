"""The measure registry (port of src/lib/measures/registry.ts): one place an agent or integration asks for a defined figure instead of
rebuilding it from reports or journal lines.

- list_measures(): every measure with its definition, dimension and the report it equals;
- get_measure(): one value, its definition, what it covers, caveats and an explain handle (the call that explains this very
  figure);
- explain_measure(): the same value with what it adds (accounts, customers or suppliers) and the journal lines or invoices
  behind it, paged.

A measure that cannot be computed answers a coded refusal (MEASURE_* in api.common.error_registry) with a Swedish sentence; a
transient database failure is raised again so the door answers it as one."""

# ruff: noqa: E501 - the definitions and sentences are kept on one line, verbatim from the TS

import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, cast
from urllib.parse import urlencode
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_roles import AccountRoleError
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.common.errors import get_structured_error
from api.reports.measures.definitions import MEASURE_DEFINITIONS
from api.reports.measures.explain import DEFAULT_DRILLDOWN_LIMIT, MAX_DRILLDOWN_LIMIT, page_of
from api.reports.measures.params import resolve_scope, scope_params
from api.reports.measures.types import (
  DIMENSION_PARAMS,
  MEASURE_IDS,
  AnyMeasureDefinition,
  MeasureContext,
  MeasureId,
  MeasureParams,
  MeasureRefusal,
  ResolvedScope,
  VatPeriodScope,
)

log = structlog.get_logger("measures")

_BY_ID: dict[str, AnyMeasureDefinition] = {measure.id: measure for measure in MEASURE_DEFINITIONS}
REGISTERED_MEASURE_IDS: tuple[MeasureId, ...] = tuple(measure.id for measure in MEASURE_DEFINITIONS)


def list_measures() -> list[dict[str, Any]]:
  """listMeasures: [{measure_id, name_sv, name_en, definition, definition_sv, unit, dimension, parameters, equals}]."""
  return [
    {
      "measure_id": m.id,
      "name_sv": m.name_sv,
      "name_en": m.name_en,
      "definition": m.definition,
      "definition_sv": m.definition_sv,
      "unit": m.unit,
      "dimension": m.dimension,
      "parameters": list(DIMENSION_PARAMS[m.dimension]),
      "equals": m.equals,
    }
    for m in MEASURE_DEFINITIONS
  ]


def _unknown_measure(measure_id: str) -> OperationOutcome:
  return OperationOutcome(
    ok=False,
    code="MEASURE_NOT_FOUND",
    message_sv=f"Måttet {json.dumps(measure_id, ensure_ascii=False)} finns inte. Giltiga mått: {', '.join(MEASURE_IDS)}.",
    details={"measure_id": measure_id, "valid": list(MEASURE_IDS)},
  )


async def _guarded(ctx: MeasureContext, measure: AnyMeasureDefinition, work: Callable[[], Awaitable[dict[str, Any]]]) -> OperationOutcome:
  """guarded: what cannot be computed becomes a coded refusal. A transient failure (timeout, deadlock, dropped connection) is raised
  again: the door answers it as retryable, and nothing is ever reported as a zero."""
  try:
    # A savepoint, so a refused measure leaves the caller's transaction usable.
    async with ctx.session.begin_nested():
      return OperationOutcome(ok=True, data=await work())
  except MeasureRefusal as refusal:
    return OperationOutcome(ok=False, code=refusal.code, message_sv=refusal.message_sv, details={"measure_id": measure.id, **refusal.details})
  except AccountRoleError as error:
    return OperationOutcome(
      ok=False,
      code="MEASURE_ACCOUNT_ROLE_UNAVAILABLE",
      message_sv=f"{measure.name_sv} kan inte beräknas: bolagets land ({error.jurisdiction or 'okänt'}) har inget konto för rollen {error.role}. Inget värde har räknats fram.",
      details={"measure_id": measure.id, "role": error.role, "jurisdiction": error.jurisdiction, "reason": error.code},
    )
  except Exception as error:
    if get_structured_error(error).retryable:
      raise
    log.exception("measure source failed", measureId=measure.id)
    report = measure.equals["report"]
    return OperationOutcome(
      ok=False,
      code="MEASURE_SOURCE_FAILED",
      message_sv=f"{measure.name_sv} kunde inte beräknas: underlaget ({report}) gick inte att läsa. Inget värde har räknats fram.",
      details={"measure_id": measure.id, "report": report},
    )


def _explain_handle(company_id: UUID | str, measure_id: MeasureId, scope: ResolvedScope) -> dict[str, Any]:
  """The call that answers the explanation of the same figure."""
  params = scope_params(scope)
  return {
    "tool": "gnubok_explain_measure",
    "arguments": {"measure_id": measure_id, **params},
    "v1_path": f"/api/v1/companies/{company_id}/measures/{measure_id}/explain?{urlencode(params)}",
  }


async def get_measure(
  session: AsyncSession, company_id: UUID | str, measure_id: str, params: Mapping[str, Any], *, today: str | None = None
) -> OperationOutcome:
  """getMeasure: one measure's value: `data` is the MeasureValue (measure_id, names, definition, unit, value, count, as_of, period,
  vat_period, equals, caveats, data_status, explain), or a coded refusal. `today` is the Stockholm calendar date."""
  measure = _BY_ID.get(measure_id)
  if measure is None:
    return _unknown_measure(measure_id)
  ctx = MeasureContext(session, company_id)

  async def answer() -> dict[str, Any]:
    scope = await resolve_scope(ctx, measure, cast(MeasureParams, params), today)
    result = (await measure.compute(ctx, scope)).result
    vat_period = {"period_type": scope.period_type, "year": scope.year, "period": scope.period} if isinstance(scope, VatPeriodScope) else None
    return {
      "measure_id": measure.id,
      "name_sv": measure.name_sv,
      "name_en": measure.name_en,
      "definition": measure.definition,
      "unit": measure.unit,
      "value": result["value"],
      "count": result["count"],
      "as_of": result["as_of"],
      "period": result["period"],
      "vat_period": vat_period,
      "equals": measure.equals,
      "caveats": result["caveats"],
      "data_status": result["data_status"],
      "explain": _explain_handle(company_id, measure.id, scope),
    }

  return await _guarded(ctx, measure, answer)


async def explain_measure(
  session: AsyncSession,
  company_id: UUID | str,
  measure_id: str,
  params: Mapping[str, Any],
  *,
  limit: int = DEFAULT_DRILLDOWN_LIMIT,
  offset: int = 0,
  today: str | None = None,
) -> OperationOutcome:
  """explainMeasure: one measure's value and what it adds, down to the journal lines or invoices: `data` is the MeasureExplanation
  (measure_id, name_sv, unit, value, count, as_of, period, equals, contributors, drilldown {kind, items, total, offset,
  next_offset}, reconciles, reconciliation_note), or a coded refusal."""
  measure = _BY_ID.get(measure_id)
  if measure is None:
    return _unknown_measure(measure_id)
  ctx = MeasureContext(session, company_id)
  limit, offset = min(max(limit, 1), MAX_DRILLDOWN_LIMIT), max(offset, 0)

  async def answer() -> dict[str, Any]:
    scope = await resolve_scope(ctx, measure, cast(MeasureParams, params), today)
    computed = await measure.compute(ctx, scope)
    contributors, drilldown, problems = await measure.explain(ctx, scope, computed)
    items, total, next_offset = page_of(cast(list[Any], drilldown["items"]), limit=limit, offset=offset)
    result = computed.result
    return {
      "measure_id": measure.id,
      "name_sv": measure.name_sv,
      "unit": measure.unit,
      "value": result["value"],
      "count": result["count"],
      "as_of": result["as_of"],
      "period": result["period"],
      "equals": measure.equals,
      "contributors": contributors,
      "drilldown": {"kind": drilldown["kind"], "items": items, "total": total, "offset": offset, "next_offset": next_offset},
      "reconciles": not problems,
      "reconciliation_note": "; ".join(problems) or None,
    }

  return await _guarded(ctx, measure, answer)
