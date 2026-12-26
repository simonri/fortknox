"""What is filed to Skatteverket (src/extensions/general/skatteverket/lib/declaration-prep.ts): the only place that computes the
momsuppgift and loads the AGI XML, shared by the routes and the commit services, so what was reviewed is what is filed."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.common.structured_errors import get_error_entry
from api.companies.org_number import company_redovisare
from api.reports import service as reports_service
from api.reports import vat_declaration
from api.salary.agi import generate_declaration
from api.salary.agi_submission_state import agi_filed_for_run
from api.salary.rows import json_row
from api.skatteverket.format import VatPeriodType, format_redovisningsperiod
from api.skatteverket.mappers import rutor_to_momsuppgift


@dataclass(frozen=True, slots=True)
class VatPeriodInput:
  period_type: VatPeriodType
  year: int
  period: int
  # The räkenskapsår of a helårsmoms: a broken one ends in its own month, not December.
  fiscal_period_id: str | None = None


@dataclass(frozen=True, slots=True)
class VatDeclarationPrep:
  """`declaration` is what the momsuppgift was mapped from: every filing path hands it to vat_filing_verdict before its first
  Skatteverket call, so the verdict judges exactly the figures filed."""

  redovisare: str
  redovisningsperiod: str
  momsuppgift: dict[str, Any]
  declaration: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class AgiUnderlagPrep:
  arbetsgivare: str
  period: str
  salary_run_id: str
  xml: str
  period_year: int
  period_month: int


class DeclarationPrepError(Exception):
  """What could not be prepared, worded for the person."""

  def __init__(self, message: str, code: str | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.code = code


async def resolve_redovisare(session: AsyncSession, company_id: str) -> str:
  """The company's 12-digit redovisare."""
  redovisare = await company_redovisare(session, UUID(company_id))
  if not redovisare:
    raise DeclarationPrepError("Organisationsnummer saknas i företagsinställningar")
  return redovisare


_REDOVISNINGSPERIOD = re.compile(r"(19|20)[0-9]{2}(0[1-9]|1[0-2])")


async def resolve_redovisningsperiod(session: AsyncSession, company_id: str, period: VatPeriodInput) -> str:
  """The YYYYMM a VAT period files under. Helårsmoms is filed per räkenskapsår (SFL 26 kap 10-11 §§), so a yearly one is the
  month its fiscal year ends; monthly and quarterly are calendar periods by law."""
  fiscal_year_end: tuple[int, int] | None = None
  if period.period_type == "yearly":
    end = str((await reports_service.resolve_period_dates(session, company_id, "yearly", period.year, period.period, period.fiscal_period_id))["end"])
    fiscal_year_end = (int(end[:4]), int(end[5:7]))
  known = period.period_type in ("monthly", "quarterly", "yearly") and isinstance(period.year, int) and isinstance(period.period, int)
  redovisningsperiod = format_redovisningsperiod(period.period_type, period.year, period.period, fiscal_year_end) if known else "undefined"
  # Last line of defence before the value becomes a Skatteverket URL segment.
  if not _REDOVISNINGSPERIOD.fullmatch(redovisningsperiod):
    raise DeclarationPrepError(
      f'Ogiltig redovisningsperiod "{redovisningsperiod}" för period_type={period.period_type}, year={period.year}, period={period.period}',
      "VALIDATION_ERROR",
    )
  return redovisningsperiod


async def build_momsuppgift(session: AsyncSession, company_id: str, period: VatPeriodInput) -> VatDeclarationPrep:
  """The momsuppgift filed for a period, from the general ledger."""
  redovisare = await resolve_redovisare(session, company_id)
  redovisningsperiod = await resolve_redovisningsperiod(session, company_id, period)
  declaration = await vat_declaration.calculate_vat_declaration(
    session, company_id, period.period_type, period.year, period.period, fiscal_period_id=period.fiscal_period_id
  )
  return VatDeclarationPrep(redovisare, redovisningsperiod, rutor_to_momsuppgift(declaration["rutor"]), declaration)


_AGI_SUBMITTABLE_RUN_STATUSES = ("review", "approved", "paid", "booked")
"""Finalised payroll only."""

_agi_refresh_log = create_logger("skatteverket/agi-refresh")


@dataclass(frozen=True, slots=True)
class AgiRefreshed:
  """replaced: the fresh generation differed and is now the stored underlag; unchanged: the stored one already matched; filed:
  the run's declaration carries its kvittens and is left alone; skipped: nothing to refresh (build_agi_underlag refuses it)."""

  outcome: Literal["replaced", "unchanged", "filed", "skipped"]


@dataclass(frozen=True, slots=True)
class AgiRefreshFailure:
  code: str
  http_status: int
  error: str
  details: dict[str, Any] | None = None


async def _latest_agi_declaration(session: AsyncSession, company_id: str, salary_run_id: str) -> Mapping[str, Any] | None:
  sql = "SELECT * FROM agi_declarations WHERE company_id = :c AND salary_run_id = CAST(:run AS uuid) ORDER BY created_at DESC LIMIT 1"
  row = (await session.execute(text(sql), {"c": UUID(company_id), "run": salary_run_id})).mappings().first()
  return json_row(row) if row else None


async def _salary_run(session: AsyncSession, company_id: str, salary_run_id: str) -> Mapping[str, Any] | None:
  try:
    run_id = UUID(salary_run_id)
  except ValueError:
    return None
  sql = "SELECT status, agi_generated_at, agi_submitted_at FROM salary_runs WHERE id = :id AND company_id = :c"
  row = (await session.execute(text(sql), {"id": run_id, "c": UUID(company_id)})).mappings().first()
  return json_row(row) if row else None


async def refresh_agi_underlag(session: AsyncSession, company_id: str, user_id: str, salary_run_id: str) -> AgiRefreshed | AgiRefreshFailure:
  """Bring the run's stored AGI underlag up to date before it is posted, so what is filed is what the generator makes of today's
  data, never an XML stored before a generator fix (crm#1265). A filed declaration is never touched: a correction goes through
  a correction run. The stored XML is always the XML that was sent."""
  if not salary_run_id:
    return AgiRefreshed("skipped")
  run = await _salary_run(session, company_id, salary_run_id)
  if run is None or run["status"] not in _AGI_SUBMITTABLE_RUN_STATUSES:
    return AgiRefreshed("skipped")
  if run["agi_submitted_at"]:
    return AgiRefreshed("filed")
  declaration = await _latest_agi_declaration(session, company_id, salary_run_id)
  if agi_filed_for_run(run, declaration):
    return AgiRefreshed("filed")

  result = await generate_declaration.generate_agi_declaration(
    session,
    company_id=UUID(company_id),
    user_id=UUID(user_id),
    # The contact e-mail falls back to the profile's; a session e-mail is not available on every submit path (MCP approval).
    user_email=None,
    salary_run_id=salary_run_id,
    log=_agi_refresh_log,
    request_id=str(uuid4()),
    write_only_if_changed=True,
  )
  if not result.ok:
    code = result.code or "INTERNAL_ERROR"
    details = result.details if isinstance(result.details, dict) else None
    entry = get_error_entry(code)
    said = details.get("message") if details else None
    message = said if isinstance(said, str) else entry.message_sv if entry else f"AGI kunde inte genereras ({code})."
    return AgiRefreshFailure(code, result.status or (entry.http_status if entry else 500), message, details)
  if result.filed:
    return AgiRefreshed("filed")
  if result.unchanged:
    return AgiRefreshed("unchanged")

  _agi_refresh_log.info(
    "AGI underlag regenerated before submit: stored XML replaced",
    {
      "companyId": company_id,
      "salaryRunId": salary_run_id,
      "agiDeclarationId": result.agi_declaration_id,
      "previousDeclarationId": str(declaration["id"]) if declaration else None,
      "previousStatus": declaration["status"] if declaration else None,
    },
  )
  return AgiRefreshed("replaced")


async def build_agi_underlag(session: AsyncSession, company_id: str, salary_run_id: str) -> AgiUnderlagPrep:
  """The stored AGI XML of a salary run, with the arbetsgivare and period the later calls use. A run that is not finalised is
  refused: its figures would be wrong and need a rättelse."""
  if not salary_run_id:
    raise DeclarationPrepError("Saknar obligatoriskt fält: salaryRunId")
  run = await _salary_run(session, company_id, salary_run_id)
  if run is None:
    raise DeclarationPrepError("Lönekörning hittades inte")
  if run["status"] not in _AGI_SUBMITTABLE_RUN_STATUSES:
    raise DeclarationPrepError("AGI kan bara skickas till Skatteverket efter granskning")
  arbetsgivare = await resolve_redovisare(session, company_id)
  # The latest row covers corrections too: they overwrite xml_content in place.
  declaration = await _latest_agi_declaration(session, company_id, salary_run_id)
  if declaration is None or not declaration["xml_content"]:
    raise DeclarationPrepError(
      'AGI-XML saknas. Generera AGI-filen först: knappen "Lämna in till Skatteverket" på lönekörningen gör det automatiskt, eller klicka "Ladda ner AGI-fil".'
    )
  year, month = declaration["period_year"], declaration["period_month"]
  return AgiUnderlagPrep(arbetsgivare, format_redovisningsperiod("monthly", year, month), salary_run_id, declaration["xml_content"], year, month)
