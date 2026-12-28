"""Filing and year-end reports, one implementation behind every door (port of src/lib/reports/filing-report-service.ts): the v1
report operations, their MCP read tools, the v1 file routes (SRU, CSV, eSKD) and, for the file builders, the dashboard's routes.

Every function here READS. The generators are the dashboard's own; nothing here recomputes a figure. What this layer adds is what
the machine doors need and a raised error cannot give: a 404 for a period that is not the company's, a stable code for the wrong
legal form, and the refusals the dashboard answers before it builds a file.

A file is {filename, contentType, bytes}, streamed as is."""

import io
import zipfile
from collections.abc import Mapping
from typing import Any

from starlette.datastructures import QueryParams

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.error_messages import UNDEFINED, get_error_message
from api.common.invariants.org_number import FilingIdentityError, org_number_key
from api.companies.entity_type import EntityType, IncomeReturn, files_income_return, resolve_company_entity_type, uses_personnummer_as_org_number
from api.companies.org_number import read_company_org_number
from api.reports import behandlingshistorik, bokslutsbilagor, dimension_cross, dimension_pnl, kassaflodesanalys, periodisk_sammanstallning, vat_declaration
from api.reports.app_version import current_app_version
from api.reports.date_range import DateRange, DateRangeError, parse_report_date_range
from api.reports.dimension_cross import DimensionCrossCursor, DimensionCrossNotReadyError, DimensionCrossScope, dimension_cross_axes_error
from api.reports.ink3 import engine as ink3_engine
from api.reports.ink3.field_table import Ink3PeriodNotSupportedError
from api.reports.periodisk_sammanstallning_csv import PsCsvBuildError, build_periodisk_sammanstallning_csv
from api.reports.repository import ReportRepository
from api.reports.vat_eskd_file import build_eskd_file
from api.tax.ink2 import engine as ink2_engine
from api.tax.ink2 import sru_generator as ink2_sru
from api.tax.ne_bilaga import engine as ne_engine
from api.tax.ne_bilaga import sru_generator as ne_sru
from api.tax.sru.encoding import encode_iso_8859_1


def _reason(error: Exception) -> dict[str, Any]:
  reason = get_error_message(error)
  return {} if reason is UNDEFINED else {"reason": reason}


def _refused(code: str, details: dict[str, Any] | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details)


def _invalid(message_sv: str) -> OperationOutcome:
  return OperationOutcome(ok=False, code="VALIDATION_ERROR", message_sv=message_sv)


async def load_report_period(ctx: OperationContext, period_id: str) -> OperationOutcome:
  """loadReportPeriod: {id, name, period_start, period_end, is_closed}. A period id from another company answers 404 here, before
  any generator reads with it."""
  try:
    period = await ReportRepository(ctx.session).readable_fiscal_period(ctx.company_id, period_id)
  except Exception as error:
    ctx.log.error("report period lookup failed", error=str(error), periodId=period_id)  # noqa: TRY400 - log.error, as the TS logged it
    return _refused("REPORT_GENERATION_FAILED")
  if period is None:
    return _refused("FISCAL_PERIOD_NOT_FOUND", {"period_id": period_id})
  return OperationOutcome(ok=True, data={key: period[key] for key in ("id", "name", "period_start", "period_end", "is_closed")})


async def _company_entity_type(ctx: OperationContext) -> EntityType:
  """The company's legal form, read the way the INK2 and NE engines read it."""
  settings = await ReportRepository(ctx.session).company_settings(ctx.company_id) or {}
  return await resolve_company_entity_type(ctx.session, ctx.company_id, settings.get("entity_type"))


async def company_uses_personnummer(ctx: OperationContext) -> bool:
  """companyUsesPersonnummer: the company's org number is the owner's personnummer (enskild firma). An unknown form masks: the
  conservative answer for an identifier."""
  try:
    return uses_personnummer_as_org_number(await _company_entity_type(ctx))
  except Exception:
    return True


def build_sru_zip(submission: Mapping[str, str]) -> bytes:
  """buildSruZip: the two SRU files Skatteverket takes ({infoSru, blanketterSru}), in ISO 8859-1 (UTF-8 mojibakes å/ä/ö and is
  rejected at upload), zipped."""
  packed = io.BytesIO()
  with zipfile.ZipFile(packed, "w") as archive:
    archive.writestr("INFO.SRU", encode_iso_8859_1(submission["infoSru"]))
    archive.writestr("BLANKETTER.SRU", encode_iso_8859_1(submission["blanketterSru"]))
  return packed.getvalue()


# The income tax returns


async def _declaration(ctx: OperationContext, period_id: str, form: IncomeReturn, name: str) -> OperationOutcome:
  period = await load_report_period(ctx, period_id)
  if not period.ok:
    return period
  try:
    if files_income_return(await _company_entity_type(ctx)) != form:
      return _refused(f"TAX_DECL_{form}_WRONG_LEGAL_FORM")
    match form:
      case "INK2":
        return OperationOutcome(ok=True, data=await ink2_engine.generate_ink2_declaration(ctx.session, ctx.company_id, period_id))
      case "NE":
        return OperationOutcome(ok=True, data=await ne_engine.generate_ne_declaration(ctx.session, ctx.company_id, period_id))
      case "INK3":
        return OperationOutcome(ok=True, data=await ink3_engine.generate_ink3_underlag(ctx.session, ctx.company_id, period_id))
  except Ink3PeriodNotSupportedError as error:
    details = {"beskattningsperiod": error.beskattningsperiod, "supported": error.supported}
    return OperationOutcome(ok=False, code=error.code, message_sv=str(error), details=details)
  except Exception as error:
    return _declaration_failed(ctx, error, name)


def _declaration_failed(ctx: OperationContext, error: Exception, name: str) -> OperationOutcome:
  if isinstance(error, FilingIdentityError):
    return _refused(error.code)
  ctx.log.error(f"{name} declaration generation failed", error=str(error))
  return _refused("TAX_DECL_GENERATION_FAILED", _reason(error))


def _sru_file(submission: Mapping[str, str], filename: str) -> OperationOutcome:
  return OperationOutcome(ok=True, data={"filename": filename, "contentType": "application/zip", "bytes": build_sru_zip(submission)})


async def get_ink2_declaration(ctx: OperationContext, period_id: str) -> OperationOutcome:
  """getInk2Declaration: the INK2Declaration of a form that files INK2."""
  return await _declaration(ctx, period_id, "INK2", "ink2")


async def get_ink2_sru_file(ctx: OperationContext, period_id: str) -> OperationOutcome:
  declaration = await get_ink2_declaration(ctx, period_id)
  if not declaration.ok:
    return declaration
  try:
    return _sru_file(ink2_sru.generate_sru_submission(declaration.data), ink2_sru.get_zip_filename(declaration.data))
  except ink2_sru.Ink2SruBlockedError as error:
    return _refused("TAX_DECL_INK2_SRU_BLOCKED", _reason(error))
  except Exception as error:
    return _declaration_failed(ctx, error, "ink2 sru")


async def get_ne_declaration(ctx: OperationContext, period_id: str) -> OperationOutcome:
  """getNeDeclaration: the NEDeclaration of an enskild firma. orgNumber is the owner's personnummer, unmasked."""
  return await _declaration(ctx, period_id, "NE", "ne-bilaga")


async def get_ne_sru_file(ctx: OperationContext, period_id: str) -> OperationOutcome:
  """getNeSruFile: built from the UNMASKED declaration: the file is the filing."""
  declaration = await get_ne_declaration(ctx, period_id)
  if not declaration.ok:
    return declaration
  try:
    return _sru_file(ne_sru.generate_ne_sru_submission(declaration.data), ne_sru.get_zip_filename(declaration.data))
  except ne_sru.NESruBlockedError as error:
    return _refused("TAX_DECL_NE_SRU_BLOCKED", _reason(error))
  except Exception as error:
    return _declaration_failed(ctx, error, "ne-bilaga sru")


async def get_ink3_underlag(ctx: OperationContext, period_id: str) -> OperationOutcome:
  """getInk3Underlag: the Ink3Underlag of an ideell förening. No file: the user types the figures into Skatteverket's e-tjänst."""
  return await _declaration(ctx, period_id, "INK3", "ink3")


# Periodisk sammanställning (EU sales list)


async def get_periodisk_sammanstallning(ctx: OperationContext, params: Mapping[str, Any]) -> OperationOutcome:
  """getPeriodiskSammanstallning: the report of {period_type, year, period} reconciled against the momsdeklaration rutor for the
  same dates, exactly what GET /reports/periodisk-sammanstallning answers."""
  try:
    report = await periodisk_sammanstallning.generate_periodisk_sammanstallning(
      ctx.session, ctx.company_id, params["period_type"], params["year"], params["period"]
    )
    return OperationOutcome(ok=True, data=await periodisk_sammanstallning.reconcile_ps_against_vat_declaration(ctx.session, ctx.company_id, report))
  except Exception as error:
    ctx.log.error("periodisk sammanställning calculation failed", error=str(error), **params)  # noqa: TRY400 - log.error, as the TS logged it
    return _refused("PS_REPORT_GENERATION_FAILED", _reason(error))


async def get_periodisk_sammanstallning_csv(ctx: OperationContext, params: Mapping[str, Any]) -> OperationOutcome:
  """getPeriodiskSammanstallningCsv: the SKV 574008 file of {period_type, year, period} as {filename, contentType, bytes}. Refused
  while the tax contact on company_settings is incomplete or the report has blocking warnings."""
  settings = await ReportRepository(ctx.session).company_settings(ctx.company_id) or {}
  filer = {key: settings.get(column) for key, column in _FILER_COLUMNS.items()}
  if not all(filer.values()):
    return _refused("PS_REPORT_MISSING_FILER_INFO")
  try:
    report = await periodisk_sammanstallning.generate_periodisk_sammanstallning(
      ctx.session, ctx.company_id, params["period_type"], params["year"], params["period"]
    )
    file = build_periodisk_sammanstallning_csv(report, filer)
  except PsCsvBuildError as error:
    if error.reason in _PS_REFUSALS:
      return OperationOutcome(ok=False, code=_PS_REFUSALS[error.reason], details={"message": get_error_message(error)})
    return _ps_failed(ctx, error, params)
  except Exception as error:
    return _ps_failed(ctx, error, params)
  return OperationOutcome(ok=True, data={"filename": file.filename, "contentType": file.mime_type, "bytes": file.content})


_FILER_COLUMNS = {
  "organization_number": "org_number",
  "contact_name": "tax_contact_name",
  "contact_phone": "tax_contact_phone",
  "contact_email": "tax_contact_email",
}
_PS_REFUSALS: dict[str, str] = {"BLOCKING_WARNINGS": "PS_REPORT_CSV_BLOCKED_BY_ERRORS", "MISSING_FILER_INFO": "PS_REPORT_MISSING_FILER_INFO"}


def _ps_failed(ctx: OperationContext, error: Exception, params: Mapping[str, Any]) -> OperationOutcome:
  ctx.log.error("periodisk sammanställning CSV failed", error=str(error), **params)
  return _refused("PS_REPORT_GENERATION_FAILED", _reason(error))


# Momsdeklaration eSKD file


def no_helarsmoms_period_failure(error: Exception) -> OperationOutcome | None:
  """noHelarsmomsPeriodFailure: the refusal of a yearly `year` no recorded räkenskapsår ends in, as resolve_period_dates makes it.
  There is no helårsmoms period to file or settle, so it is the caller's to change, with the sentence naming the räkenskapsår that
  exist, never a failed generation. None for any other error."""
  if getattr(error, "code", None) != "VAT_REPORT_FISCAL_YEAR_NOT_FOUND":
    return None
  return OperationOutcome(
    ok=False,
    code="VAT_REPORT_FISCAL_YEAR_NOT_FOUND",
    message_sv=get_error_message(error),
    message_en=str(error),
    remediation=getattr(error, "remediation", None),
  )


async def get_vat_eskd_file(ctx: OperationContext, params: Mapping[str, Any]) -> OperationOutcome:
  """getVatEskdFile: the eSKDUpload XML of {period_type, year, period, fiscal_period_id} as {filename, contentType, bytes}. Refused
  without a valid org number, on the reading the builder writes the header with: the file would be rejected."""
  if await ReportRepository(ctx.session).company_settings(ctx.company_id) is None:
    return OperationOutcome(ok=False, code="VAT_ESKD_SETTINGS_MISSING")
  org_number = await read_company_org_number(ctx.session, ctx.company_id)
  if not org_number or org_number_key(org_number) is None:
    return OperationOutcome(ok=False, code="VAT_ESKD_ORG_NUMBER_INVALID")
  fiscal_period_id = params.get("fiscal_period_id")
  if fiscal_period_id:
    known = await load_report_period(ctx, fiscal_period_id)
    if not known.ok:
      return known
  try:
    declaration = await vat_declaration.calculate_vat_declaration(
      ctx.session, ctx.company_id, params["period_type"], params["year"], params["period"], fiscal_period_id=fiscal_period_id
    )
    period = declaration["period"]
    xml = build_eskd_file(declaration["rutor"], {"orgNumber": org_number, "periodEnd": period["end"]})
  except Exception as error:
    if no_period := no_helarsmoms_period_failure(error):
      return no_period
    ctx.log.error("eSKD file generation failed", error=str(error), **params)  # noqa: TRY400 - log.error, as the TS logged it
    return _refused("VAT_REPORT_GENERATION_FAILED", _reason(error))
  data = {
    "filename": f"momsdeklaration-{period['start']}--{period['end']}.xml",
    "contentType": "application/xml; charset=ISO-8859-1",
    "bytes": xml.encode("latin-1"),
  }
  return OperationOutcome(ok=True, data=data)


# Kassaflödesanalys, bokslutsbilagor, behandlingshistorik


async def get_kassaflodesanalys(ctx: OperationContext, period_id: str) -> OperationOutcome:
  period = await load_report_period(ctx, period_id)
  if not period.ok:
    return period
  try:
    data = await kassaflodesanalys.generate_kassaflodesanalys_with_statement(ctx.session, ctx.company_id, period_id, include_previous_year=True)
    return OperationOutcome(ok=True, data=data)
  except Exception as error:
    # The tax bridge refuses a year whose tax postings it cannot split: a stable code the caller can act on, not a server fault.
    if getattr(error, "code", None) == "CASH_FLOW_TAX_ALLOCATION_REQUIRED":
      return _refused("CASH_FLOW_TAX_ALLOCATION_REQUIRED")
    ctx.log.error("kassaflödesanalys generation failed", error=str(error), periodId=period_id)  # noqa: TRY400 - log.error, as the TS logged it
    return _refused("REPORT_GENERATION_FAILED")


async def get_bokslutsbilagor(ctx: OperationContext, period_id: str) -> OperationOutcome:
  """getBokslutsbilagor: the bokslutsbilagor pärm, signers and uploaders by their labels."""
  try:
    report = await bokslutsbilagor.generate_bokslutsbilagor(
      ctx.session,
      ctx.company_id,
      period_id,
      user_id=ctx.user_id,
      resolve_user_labels=lambda ids: behandlingshistorik.resolve_user_labels_from_profiles(ctx.session, ids, ctx.company_id),
      app_version=current_app_version(),
    )
  except Exception as error:
    ctx.log.error("bokslutsbilagor generation failed", error=str(error), periodId=period_id)  # noqa: TRY400 - log.error, as the TS logged it
    return _refused("REPORT_GENERATION_FAILED")
  return _refused("FISCAL_PERIOD_NOT_FOUND", {"period_id": period_id}) if report is None else OperationOutcome(ok=True, data=report)


def _date_range(params: Mapping[str, Any], period: Mapping[str, str]) -> DateRange:
  """The from_date and to_date of an operation, held to the dashboard routes' rules: inside the period, from not after to."""
  return parse_report_date_range(QueryParams([(key, params[key]) for key in ("from_date", "to_date") if params.get(key)]), period)


async def get_behandlingshistorik(ctx: OperationContext, params: Mapping[str, Any]) -> OperationOutcome:
  """getBehandlingshistorik (BFL 5 kap. 11 §, BFNAR 2013:2 p. 9.16) of `period_id`, optionally narrowed to {from_date, to_date}
  inside it and to one `category`: the filters of GET /reports/behandlingshistorik."""
  period_id = params["period_id"]
  period = await load_report_period(ctx, period_id)
  if not period.ok:
    return period
  try:
    _date_range(params, period.data)
  except DateRangeError as error:
    return _invalid(str(error))
  category = params.get("category")
  try:
    report = await behandlingshistorik.generate_behandlingshistorik(
      ctx.session,
      ctx.company_id,
      period_id=period_id,
      from_date=params.get("from_date"),
      to_date=params.get("to_date"),
      categories=[category] if category else None,
      app_version=current_app_version(),
    )
  except Exception as error:
    # Logged only: the message can carry table names and SQL.
    ctx.log.error("behandlingshistorik generation failed", error=str(error), periodId=period_id)  # noqa: TRY400 - log.error, as the TS logged it
    return _refused("REPORT_GENERATION_FAILED")
  return _refused("FISCAL_PERIOD_NOT_FOUND", {"period_id": period_id}) if report is None else OperationOutcome(ok=True, data=report)


# Resultat per dimension, and across two


async def get_dimension_pnl(ctx: OperationContext, params: Mapping[str, Any]) -> OperationOutcome:
  """getDimensionPnl of {period_id, dim_no, from_date, to_date}; dim_no is a SIE dimension number as a string ('6' projekt, '1'
  kostnadsställe)."""
  period = await load_report_period(ctx, params["period_id"])
  if not period.ok:
    return period
  try:
    window = _date_range(params, period.data)
  except DateRangeError as error:
    return _invalid(str(error))
  try:
    data = await dimension_pnl.generate_dimension_pnl(
      ctx.session, ctx.company_id, params["period_id"], params["dim_no"], from_date=window.from_date, to_date=window.to_date
    )
    return OperationOutcome(ok=True, data=data)
  except Exception as error:
    ctx.log.error("dimension pnl generation failed", error=str(error), **params)  # noqa: TRY400 - log.error, as the TS logged it
    return _refused("REPORT_GENERATION_FAILED", _reason(error))


async def _dimension_cross_scope(ctx: OperationContext, params: Mapping[str, Any]) -> DimensionCrossScope | OperationOutcome:
  """The axes, the period and its window, checked as the dashboard routes check them."""
  axes = {key: params.get(key) for key in ("dim_a", "dim_b", "account_from", "account_to")}
  invalid = dimension_cross_axes_error(**axes)
  if invalid:
    return _invalid(invalid)
  period = await load_report_period(ctx, params["period_id"])
  if not period.ok:
    return period
  try:
    window = _date_range(params, period.data)
  except DateRangeError as error:
    return _invalid(str(error))
  return DimensionCrossScope(
    dim_a=params["dim_a"],
    dim_b=params["dim_b"],
    account_from=params.get("account_from"),
    account_to=params.get("account_to"),
    from_date=window.from_date,
    to_date=window.to_date,
  )


def _dimension_cross_failed(ctx: OperationContext, error: Exception, params: Mapping[str, Any]) -> OperationOutcome:
  if isinstance(error, DimensionCrossNotReadyError):
    return _refused(error.code)
  ctx.log.error("dimension cross generation failed", error=str(error), **params)
  return _refused("REPORT_GENERATION_FAILED", _reason(error))


async def get_dimension_cross(ctx: OperationContext, params: Mapping[str, Any]) -> OperationOutcome:
  """getDimensionCross of {period_id, dim_a, dim_b, account_from, account_to, from_date, to_date}."""
  scope = await _dimension_cross_scope(ctx, params)
  if isinstance(scope, OperationOutcome):
    return scope
  try:
    return OperationOutcome(ok=True, data=await dimension_cross.generate_dimension_cross(ctx.session, ctx.company_id, params["period_id"], scope))
  except Exception as error:
    return _dimension_cross_failed(ctx, error, params)


async def get_dimension_cross_lines(ctx: OperationContext, params: Mapping[str, Any]) -> OperationOutcome:
  """getDimensionCrossLines: the lines behind the cell {code_a, code_b} of get_dimension_cross's matrix, a left out code the "(Utan
  dimension)" row or column, after the cursor {after_date, after_voucher, after_line}."""
  scope = await _dimension_cross_scope(ctx, params)
  if isinstance(scope, OperationOutcome):
    return scope
  cursor = [params.get(key) for key in ("after_date", "after_voucher", "after_line")]
  if None in cursor and any(value is not None for value in cursor):
    return _invalid("after_date, after_voucher och after_line anges tillsammans.")
  try:
    data = await dimension_cross.fetch_dimension_cross_lines(
      ctx.session,
      ctx.company_id,
      params["period_id"],
      scope,
      code_a=params.get("code_a"),
      code_b=params.get("code_b"),
      after=None if None in cursor else DimensionCrossCursor(*cursor),
      limit=params.get("limit"),
    )
    return OperationOutcome(ok=True, data=data)
  except Exception as error:
    return _dimension_cross_failed(ctx, error, params)
