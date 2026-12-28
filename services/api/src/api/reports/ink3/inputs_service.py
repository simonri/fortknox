"""The INK3 inputs' rules, behind the dashboard route (port of src/lib/reports/ink3/inputs-service.ts): the period is the company's,
the company files INK3, the period has a pinned field table, and every override fits its field. Reading needs only the first."""

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.companies.entity_type import files_income_return, resolve_company_entity_type
from api.reports.filing_report_service import load_report_period
from api.reports.ink3.field_table import Ink3PeriodNotSupportedError, resolve_ink3_field_table
from api.reports.ink3.inputs import Ink3InputsBody, load_ink3_inputs, save_ink3_inputs, validate_ink3_overrides


async def get_ink3_underlag_inputs(ctx: OperationContext, period_id: str) -> OperationOutcome:
  period = await load_report_period(ctx, period_id)
  if not period.ok:
    return period
  return OperationOutcome(ok=True, data=await load_ink3_inputs(ctx.session, ctx.company_id, period_id))


async def put_ink3_underlag_inputs(ctx: OperationContext, period_id: str, body: Ink3InputsBody) -> OperationOutcome:
  period = await load_report_period(ctx, period_id)
  if not period.ok:
    return period
  if files_income_return(await resolve_company_entity_type(ctx.session, ctx.company_id)) != "INK3":
    return OperationOutcome(ok=False, code="TAX_DECL_INK3_WRONG_LEGAL_FORM")
  try:
    table = resolve_ink3_field_table(period.data["period_end"])
  except Ink3PeriodNotSupportedError as error:
    details = {"beskattningsperiod": error.beskattningsperiod, "supported": error.supported}
    return OperationOutcome(ok=False, code=error.code, message_sv=str(error), details=details)
  issues = validate_ink3_overrides(table, body.field_overrides)
  if issues:
    return OperationOutcome(ok=False, code="VALIDATION_ERROR", message_sv=" ".join(issue["message"] for issue in issues), details={"issues": issues})
  return OperationOutcome(ok=True, data=await save_ink3_inputs(ctx.session, ctx.company_id, period_id, ctx.user_id, body))
