"""Typed company-setup input for the agent and API creation paths (port of src/lib/company/onboarding-input.ts).

The MCP tool gnubok_create_company and POST /api/v1/companies turn this input into the same `settings` +
`fiscal_period` shape the web wizard hands to create_company_core. Compliance rules that are never skipped: a
VAT-registered company needs a moms_period (without it the deadline engine silently generates zero VAT deadlines) and
an org_number, F-skatt is stated explicitly, and an enskild firma stays on the calendar year even in its first year.
"""

from dataclasses import dataclass
from typing import Annotated, Any, Literal

from api.bookkeeping.validate_period_duration import check_period_duration
from api.common.invariants.org_number import normalize_org_number
from api.common.invariants.zod import SaneIsoDateSchema
from api.common.zod import OMIT, RefineCtx, ZBool, ZInt, ZodModel, ZString, gte, lte, max_len, min_len, trim, uuid, zod_refine
from api.companies.company_helpers import ComputedFiscalPeriod, compute_fiscal_period, fiscal_year_start_month_for
from api.companies.entity_type import EntityType, default_accounting_method, fiscal_year_locked_to_calendar, is_entity_type_creatable
from api.vat import service as vat_service


class FirstFiscalYear(ZodModel):
  start: SaneIsoDateSchema
  end: SaneIsoDateSchema


class CompanySetupSchema(ZodModel):
  name: Annotated[ZString, trim(), min_len(1), max_len(200)]
  entity_type: EntityType
  org_number: Annotated[ZString, trim(), min_len(1), max_len(20)] = OMIT
  vat_registered: ZBool
  moms_period: Literal["monthly", "quarterly", "yearly"] | None = None
  # Optional since 2026-08-26 (minimal onboarding input is orgnr + moms period); defaulted by form in
  # plan_company_setup and flagged there so previews present it for confirmation.
  accounting_method: Literal["accrual", "cash"] = OMIT
  # Godkänd för F-skatt. Explicit on purpose: never assumed (SE-R-005 risk).
  f_skatt: ZBool
  # 1-12. Ignored for enskild firma (always calendar year).
  fiscal_year_start_month: Annotated[ZInt, gte(1), lte(12)] = OMIT
  # First fiscal year of a newly formed company (BFL 3 kap.): may be shorter or longer than 12 months.
  first_fiscal_year: FirstFiscalYear = OMIT
  address_line1: Annotated[ZString, trim(), max_len(200)] = OMIT
  postal_code: Annotated[ZString, trim(), max_len(20)] = OMIT
  city: Annotated[ZString, trim(), max_len(100)] = OMIT
  # Team (byrå) to attach the company to. Defaults to the caller's own team.
  team_id: Annotated[ZString, uuid()] = OMIT

  @zod_refine
  def _refine(self) -> "CompanySetupSchema":
    ctx = RefineCtx()
    if self.entity_type is not None and not is_entity_type_creatable(self.entity_type):
      ctx.add(f"entity_type {self.entity_type} is not enabled on this deployment yet.", ["entity_type"])
    if self.vat_registered and not self.moms_period:
      ctx.add(
        "moms_period is required when vat_registered is true: without it no VAT deadlines are generated (silent misconfiguration).",
        ["moms_period"],
      )
    if not self.vat_registered and self.moms_period:
      ctx.add("moms_period must be omitted when the company is not VAT-registered.", ["moms_period"])
    if vat_service.vat_registered_without_org_number(self.vat_registered, self.org_number):
      ctx.add(
        "org_number is required for a VAT-registered company: the momsregistreringsnummer on every invoice is derived from it (ML 17 kap 24 §).",
        ["org_number"],
      )
    first = self.first_fiscal_year
    if (
      first is not None
      and self.entity_type is not None
      and (issue := check_period_duration(first.start, first.end, is_first_period=True, calendar_year_only=fiscal_year_locked_to_calendar(self.entity_type)))
      is not None
      and issue.rule == "not_calendar_year_end"
    ):
      ctx.add(
        (
          "An enskild firma always closes its fiscal year on 31 December (BFL 3 kap. 1 §): the first year may be shorter or up to 18 months, "
          + "but must end on 12-31."
        ),
        ["first_fiscal_year", "end"],
      )
    if self.org_number and normalize_org_number(self.org_number) is None:
      ctx.add("org_number is not a valid Swedish organisationsnummer.", ["org_number"])
    ctx.done()
    return self


@dataclass(frozen=True, slots=True)
class FiscalPeriodInput:
  start_date: str
  end_date: str
  name: str


@dataclass(frozen=True, slots=True)
class CreateCompanyInput:
  """lib/company/create-company.ts CreateCompanyInput."""

  entity_type: EntityType
  company_name: str
  # Raw org number as typed; normalised by create_company_core, refused when malformed.
  org_number: str | None
  # company_settings partial to persist; UI-only and managed fields are stripped by create_company_core.
  settings: dict[str, Any]
  fiscal_period: FiscalPeriodInput
  tic_lookup: Any = None
  # Whether the profile derived from the legal form also becomes the company's profile (companies.profile_id). The
  # derived profile is always recorded as a suggestion; only public signup with PROFILES_APPLY_ON_SIGNUP on applies it
  # (api.companies.signup_profile). Default False: the company keeps Standard (allt på).
  apply_derived_profile: bool = False


@dataclass(frozen=True, slots=True)
class CompanySetupPlan:
  ok: bool
  input: CreateCompanyInput | None = None
  # What the fiscal period resolved to, for previews.
  fiscal_period: FiscalPeriodInput | None = None
  # Values plan_company_setup filled in, so previews can flag them.
  accounting_method: Literal["accrual", "cash"] | None = None
  accounting_method_defaulted: bool = False
  error: str | None = None


def _next_month_after(end: str) -> int:
  """The fiscal_year_start_month implied by a first fiscal year ending in `end`."""
  parts = end.split("-")
  try:
    end_month = int(parts[1]) if len(parts) > 1 else None
  except ValueError:
    end_month = None
  if end_month is None or not 1 <= end_month <= 12:
    return 1
  return 1 if end_month == 12 else end_month + 1


def plan_company_setup(setup: CompanySetupSchema) -> CompanySetupPlan:
  """Resolve validated setup input into the creation payload. The only failure left is an invalid fiscal period."""
  calendar_year_only = fiscal_year_locked_to_calendar(setup.entity_type)
  first_year = setup.first_fiscal_year
  start_month = fiscal_year_start_month_for({"entity_type": setup.entity_type, "fiscal_year_start_month": setup.fiscal_year_start_month})
  accounting_method = setup.accounting_method if setup.accounting_method is not None else default_accounting_method(setup.entity_type)

  settings: dict[str, Any] = {
    "entity_type": setup.entity_type,
    "company_name": setup.name,
    "org_number": normalize_org_number(setup.org_number) if setup.org_number else None,
    "vat_registered": setup.vat_registered,
    "vat_number": vat_service.derive_swedish_vat_number(setup.org_number) if setup.vat_registered else None,
    "moms_period": (setup.moms_period or None) if setup.vat_registered else None,
    "accounting_method": accounting_method,
    "f_skatt": setup.f_skatt,
    # Enskild firma is calendar-year by law, with or without a first year.
    "fiscal_year_start_month": 1 if calendar_year_only else (_next_month_after(first_year.end) if first_year is not None else start_month),
  }
  if setup.address_line1:
    settings["address_line1"] = setup.address_line1
  if setup.postal_code:
    settings["postal_code"] = setup.postal_code
  if setup.city:
    settings["city"] = setup.city
  # Wizard helpers consumed by compute_fiscal_period and stripped by create_company_core before the settings upsert.
  settings["is_first_fiscal_year"] = first_year is not None
  settings["first_year_start"] = first_year.start if first_year is not None else None
  settings["first_year_end"] = first_year.end if first_year is not None else None

  period: ComputedFiscalPeriod = compute_fiscal_period(settings)
  if period.error:
    return CompanySetupPlan(ok=False, error=period.error)

  fiscal_period = FiscalPeriodInput(start_date=period.start_str, end_date=period.end_str, name=period.period_name)
  return CompanySetupPlan(
    ok=True,
    input=CreateCompanyInput(
      entity_type=setup.entity_type,
      company_name=setup.name,
      org_number=setup.org_number,
      settings=settings,
      fiscal_period=fiscal_period,
    ),
    fiscal_period=fiscal_period,
    accounting_method=accounting_method,
    accounting_method_defaulted=setup.accounting_method is None,
  )
