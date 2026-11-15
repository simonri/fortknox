"""Salary schemas of lib/api/schemas.ts (employees, benefits, recurring lines, runs, absence, opening balances,
worked hours, overrides)."""

import datetime as dt
from typing import Annotated, Any, Literal

from pydantic import Field

from api.common.api_schemas._shared import AccountNumber, IsoDate, TimeString, Uuid
from api.common.invariants.zod import FiscalYearSchema
from api.common.js_json import js_key_order, js_number, js_to_number
from api.common.zod import (
  OMIT,
  RefineCtx,
  ZBool,
  ZInt,
  ZMoney,
  ZNumber,
  ZodModel,
  ZString,
  gt,
  gte,
  int_check,
  js_trim,
  lte,
  max_len,
  min_len,
  regex,
  zod_refine,
)
from api.common.zod import email as email_format
from api.dimensions.service import DimensionsBagSchema
from api.salary.service import validate_employee_bank_account, validate_jamkning

_VOUCHER_SERIES = regex(r"^[A-Z]$", "Verifikationsserie måste vara en bokstav A-Z")

type EmploymentTypeSchema = Literal["employee", "company_owner", "board_member"]
type SalaryTypeSchema = Literal["monthly", "hourly"]
type FSkattStatusSchema = Literal["a_skatt", "f_skatt", "fa_skatt", "not_verified"]
type VacationRuleSchema = Literal["procentregeln", "sammaloneregeln", "none", "semesterersattning"]
# Vacation pools on a 'vacation' payslip line.
type VacationCategorySchema = Literal["paid", "extra_paid", "saved", "unpaid", "advance"]

type SalaryLineItemTypeSchema = Literal[
  "monthly_salary",
  "hourly_salary",
  "overtime",
  "overtime_50",
  "overtime_100",
  "ob_weekday_evening",
  "ob_weekend",
  "ob_night",
  "ob_holiday",
  "bonus",
  "commission",
  "gross_deduction_pension",
  "gross_deduction_other",
  "benefit_car",
  "benefit_housing",
  "benefit_meals",
  "benefit_wellness",
  "benefit_bike",
  "benefit_other",
  "sick_karens",
  "sick_day2_14",
  "sick_day15_plus",
  "vab",
  "parental_leave",
  "vacation",
  "semesterersattning",
  "traktamente_taxfree",
  "traktamente_taxable",
  "mileage_taxfree",
  "mileage_taxable",
  "expense_reimbursement",
  "net_deduction_advance",
  "net_deduction_union",
  "net_deduction_benefit_payment",
  "net_deduction_other",
  "oresavrundning",
  "correction",
  "other",
]
# SalaryLineItemTypeSchema.exclude(['oresavrundning']): derived-only, a manual row would unbalance the verifikat.
type _ManualSalaryLineItemType = Literal[
  "monthly_salary",
  "hourly_salary",
  "overtime",
  "overtime_50",
  "overtime_100",
  "ob_weekday_evening",
  "ob_weekend",
  "ob_night",
  "ob_holiday",
  "bonus",
  "commission",
  "gross_deduction_pension",
  "gross_deduction_other",
  "benefit_car",
  "benefit_housing",
  "benefit_meals",
  "benefit_wellness",
  "benefit_bike",
  "benefit_other",
  "sick_karens",
  "sick_day2_14",
  "sick_day15_plus",
  "vab",
  "parental_leave",
  "vacation",
  "semesterersattning",
  "traktamente_taxfree",
  "traktamente_taxable",
  "mileage_taxfree",
  "mileage_taxable",
  "expense_reimbursement",
  "net_deduction_advance",
  "net_deduction_union",
  "net_deduction_benefit_payment",
  "net_deduction_other",
  "correction",
  "other",
]

type _Personnummer = Annotated[ZString, regex(r"^\d{12}$", "Personnummer måste vara 12 siffror (ÅÅÅÅMMDDNNNN)")]
type _EmploymentDegree = Annotated[ZNumber, gte(1), lte(100)]
type _HoursPerWeek = Annotated[ZNumber, gt(0), lte(80)]
type _WorkdaysPerWeek = Annotated[ZNumber, gte(1), lte(7)]
type _TaxTable = Annotated[ZInt, gte(29), lte(42)]
type _TaxColumn = Annotated[ZInt, gte(1), lte(6)]
type _VacationDays = Annotated[ZInt, gte(25), lte(40)]
type _SemestertillaggRate = Annotated[ZNumber, gte(0), lte(0.05)]
# Kollektivavtal semesterlön rate as a fraction; null = statutory 12 %.
type _VacationPayRate = Annotated[ZNumber, gte(0.12), lte(0.3)]
type _NonNegative = Annotated[ZNumber, gte(0)]
type _NonNegativeAmount = Annotated[ZMoney, gte(0)]


class EmployeeSchemaBase(ZodModel):
  """Base employee object (no refinements)."""

  first_name: Annotated[ZString, min_len(1), max_len(200)]
  last_name: Annotated[ZString, min_len(1), max_len(200)]
  personnummer: _Personnummer
  employment_type: EmploymentTypeSchema = "employee"
  employment_start: IsoDate
  employment_end: IsoDate = OMIT
  employment_degree: _EmploymentDegree = 100
  # Arbetsschema-lite: the weekly schedule driving the hourly/daily divisors.
  hours_per_week: _HoursPerWeek = 40
  workdays_per_week: _WorkdaysPerWeek = 5
  salary_type: SalaryTypeSchema = "monthly"
  monthly_salary: _NonNegativeAmount = OMIT
  hourly_rate: _NonNegativeAmount = OMIT
  tax_table_number: _TaxTable = OMIT
  tax_column: _TaxColumn = 1
  tax_municipality: Annotated[ZString, max_len(100)] = OMIT
  is_sidoinkomst: ZBool = False
  f_skatt_status: FSkattStatusSchema = "a_skatt"
  clearing_number: Annotated[ZString, max_len(10)] = OMIT
  bank_account_number: Annotated[ZString, max_len(20)] = OMIT
  vacation_rule: VacationRuleSchema = "procentregeln"
  vacation_days_per_year: _VacationDays = 25
  semestertillagg_rate: _SemestertillaggRate = 0.0043
  vacation_pay_rate: _VacationPayRate | None = None
  email: Annotated[ZString, email_format()] = OMIT
  phone: Annotated[ZString, max_len(20)] = OMIT
  address_line1: Annotated[ZString, max_len(200)] = OMIT
  postal_code: Annotated[ZString, max_len(10)] = OMIT
  city: Annotated[ZString, max_len(100)] = OMIT
  vaxa_stod_eligible: ZBool = False
  vaxa_stod_start: IsoDate = OMIT
  vaxa_stod_end: IsoDate = OMIT
  # Jämkning: a fixed percentage instead of the tax table for a bounded period; null clears the beslut.
  jamkning_percentage: Annotated[ZNumber, gte(0), lte(100)] | None = None
  jamkning_valid_from: IsoDate | None = None
  jamkning_valid_to: IsoDate | None = None
  default_dimensions: DimensionsBagSchema = OMIT


class CreateEmployeeSchema(EmployeeSchemaBase):
  @zod_refine
  def _refine(self) -> "CreateEmployeeSchema":
    ctx = RefineCtx()
    if self.salary_type == "monthly" and (self.monthly_salary is None or self.monthly_salary <= 0):
      ctx.add("Månadslön krävs och måste vara större än 0 för månadslöneform", ["monthly_salary"])
    if self.salary_type == "hourly" and (self.hourly_rate is None or self.hourly_rate <= 0):
      ctx.add("Timlön krävs och måste vara större än 0 för timlöneform", ["hourly_rate"])
    if self.f_skatt_status == "a_skatt" and not self.is_sidoinkomst and not self.tax_table_number:
      ctx.add("Skattetabell krävs för A-skatt anställda (baseras på folkbokföringskommun)", ["tax_table_number"])
    if self.tax_table_number and not self.tax_municipality:
      ctx.add("Folkbokföringskommun bör anges för att dokumentera skattetabellens underlag", ["tax_municipality"])
    if self.vaxa_stod_eligible and not self.vaxa_stod_start:
      ctx.add("Startdatum för Växa-stöd måste anges när Växa-stöd är aktiverat", ["vaxa_stod_start"])
    if self.vaxa_stod_start and self.vaxa_stod_end and self.vaxa_stod_end < self.vaxa_stod_start:
      ctx.add("Växa-stödets slutdatum måste vara efter startdatumet", ["vaxa_stod_end"])
    # Jämkning applies only with both dates set (#2058); the create body is the whole row.
    for issue in validate_jamkning(self):
      ctx.add(issue.message, [issue.field])
    # Bank details: clearing/kontonummer structure checked at entry, both empty allowed.
    for bank_issue in validate_employee_bank_account(self.clearing_number, self.bank_account_number):
      ctx.add(bank_issue.message, [bank_issue.field])
    ctx.done()
    return self


class UpdateEmployeeSchema(ZodModel):
  """EmployeeSchemaPatchBase.partial(): no create defaults; an absent key leaves the column unchanged and an
  explicit null clears a nullable one (#3008)."""

  first_name: Annotated[ZString, min_len(1), max_len(200)] = OMIT
  last_name: Annotated[ZString, min_len(1), max_len(200)] = OMIT
  personnummer: _Personnummer = OMIT
  employment_type: EmploymentTypeSchema = OMIT
  employment_start: IsoDate = OMIT
  employment_end: IsoDate | None = None
  employment_degree: _EmploymentDegree = OMIT
  hours_per_week: _HoursPerWeek = OMIT
  workdays_per_week: _WorkdaysPerWeek = OMIT
  salary_type: SalaryTypeSchema = OMIT
  monthly_salary: _NonNegativeAmount | None = None
  hourly_rate: _NonNegativeAmount | None = None
  tax_table_number: _TaxTable | None = None
  tax_column: _TaxColumn = OMIT
  tax_municipality: Annotated[ZString, max_len(100)] | None = None
  is_sidoinkomst: ZBool = OMIT
  f_skatt_status: FSkattStatusSchema = OMIT
  clearing_number: Annotated[ZString, max_len(10)] | None = None
  bank_account_number: Annotated[ZString, max_len(20)] | None = None
  vacation_rule: VacationRuleSchema = OMIT
  vacation_days_per_year: _VacationDays = OMIT
  semestertillagg_rate: _SemestertillaggRate = OMIT
  vacation_pay_rate: _VacationPayRate | None = None
  email: Annotated[ZString, email_format()] | None = None
  phone: Annotated[ZString, max_len(20)] | None = None
  address_line1: Annotated[ZString, max_len(200)] | None = None
  postal_code: Annotated[ZString, max_len(10)] | None = None
  city: Annotated[ZString, max_len(100)] | None = None
  vaxa_stod_eligible: ZBool = OMIT
  vaxa_stod_start: IsoDate | None = None
  vaxa_stod_end: IsoDate | None = None
  jamkning_percentage: Annotated[ZNumber, gte(0), lte(100)] | None = None
  jamkning_valid_from: IsoDate | None = None
  jamkning_valid_to: IsoDate | None = None
  default_dimensions: DimensionsBagSchema = OMIT

  @zod_refine
  def _refine(self) -> "UpdateEmployeeSchema":
    sent = self.model_fields_set
    ctx = RefineCtx()
    # Only when salary_type changes in this update; a null amount (clear) counts as missing.
    if self.salary_type == "monthly" and "monthly_salary" in sent and (self.monthly_salary or 0) <= 0:
      ctx.add("Månadslön måste vara större än 0 för månadslöneform", ["monthly_salary"])
    if self.salary_type == "hourly" and "hourly_rate" in sent and (self.hourly_rate or 0) <= 0:
      ctx.add("Timlön måste vara större än 0 för timlöneform", ["hourly_rate"])
    if self.salary_type == "monthly" and "monthly_salary" not in sent:
      ctx.add("Månadslön måste anges vid byte till månadslöneform", ["monthly_salary"])
    if self.salary_type == "hourly" and "hourly_rate" not in sent:
      ctx.add("Timlön måste anges vid byte till timlöneform", ["hourly_rate"])
    if self.vaxa_stod_eligible is True and "vaxa_stod_start" in sent and not self.vaxa_stod_start:
      ctx.add("Startdatum för Växa-stöd måste anges när Växa-stöd är aktiverat", ["vaxa_stod_start"])
    if self.vaxa_stod_start and self.vaxa_stod_end and self.vaxa_stod_end < self.vaxa_stod_start:
      ctx.add("Växa-stödets slutdatum måste vara efter startdatumet", ["vaxa_stod_end"])
    # Within-body date ordering only: the percentage is passed as null.
    for issue in validate_jamkning(self.model_copy(update={"jamkning_percentage": None})):
      ctx.add(issue.message, [issue.field])
    ctx.done()
    return self


# ── Benefits and recurring lines ─────────────────────────────────────────────────────────────────────────────

type EmployeeBenefitTypeSchema = Literal["bike", "car", "meals", "housing", "wellness", "other"]

# Mirrors CHECK (valid_to IS NULL OR valid_to >= valid_from) on employee_benefits: inclusive.
BENEFIT_PERIOD_ORDER_MESSAGE = '"Gäller till" måste vara samma dag som eller efter "Gäller från". Lämna fältet tomt för en löpande förmån.'


class CreateEmployeeBenefitSchema(ZodModel):
  benefit_type: EmployeeBenefitTypeSchema
  description: Annotated[ZString, min_len(1), max_len(200)]
  monthly_value: _NonNegativeAmount = OMIT
  # Bike benefit: the annual market value; the server computes monthly_value = max(0, annual - 3000) / 12.
  annual_market_value: _NonNegativeAmount = OMIT
  valid_from: IsoDate
  valid_to: IsoDate = OMIT
  metadata: dict[ZString, Any] = OMIT
  is_active: ZBool = OMIT

  @zod_refine
  def _refine(self) -> "CreateEmployeeBenefitSchema":
    ctx = RefineCtx()
    if self.benefit_type == "bike":
      if self.annual_market_value is None and self.monthly_value is None:
        ctx.add("Cykelförmån kräver årligt marknadsvärde", ["annual_market_value"])
    elif self.monthly_value is None:
      ctx.add("Månatligt förmånsvärde krävs", ["monthly_value"])
    if self.valid_to is not None and self.valid_to < self.valid_from:
      ctx.add(BENEFIT_PERIOD_ORDER_MESSAGE, ["valid_to"])
    ctx.done()
    return self


class UpdateEmployeeBenefitSchema(ZodModel):
  description: Annotated[ZString, min_len(1), max_len(200)] = OMIT
  monthly_value: _NonNegativeAmount = OMIT
  annual_market_value: _NonNegativeAmount = OMIT
  valid_from: IsoDate = OMIT
  valid_to: IsoDate | None = None
  metadata: dict[ZString, Any] = OMIT
  is_active: ZBool = OMIT

  @zod_refine
  def _refine(self) -> "UpdateEmployeeBenefitSchema":
    ctx = RefineCtx()
    if self.valid_from is not None and self.valid_to is not None and self.valid_to < self.valid_from:
      ctx.add(BENEFIT_PERIOD_ORDER_MESSAGE, ["valid_to"])
    ctx.done()
    return self


type RecurringLineItemTypeSchema = Literal[
  "gross_deduction_pension", "gross_deduction_other", "net_deduction_union", "net_deduction_benefit_payment", "net_deduction_other"
]

RECURRING_LINE_PERIOD_ORDER_MESSAGE = '"Gäller till" måste vara samma dag som eller efter "Gäller från". Lämna fältet tomt för en löpande rad.'


class CreateEmployeeRecurringLineSchema(ZodModel):
  item_type: RecurringLineItemTypeSchema
  description: Annotated[ZString, min_len(1), max_len(200)]
  amount: ZMoney
  account_number: AccountNumber = OMIT
  valid_from: IsoDate
  valid_to: IsoDate = OMIT
  metadata: dict[ZString, Any] = OMIT
  is_active: ZBool = OMIT

  @zod_refine
  def _refine(self) -> "CreateEmployeeRecurringLineSchema":
    ctx = RefineCtx()
    # Mirrors employee_recurring_lines_amount_sign: every supported type is a deduction and must be negative.
    if self.amount >= 0:
      ctx.add("Avdragsrader måste ha negativt belopp och tilläggsrader positivt belopp.", ["amount"])
    if self.valid_to is not None and self.valid_to < self.valid_from:
      ctx.add(RECURRING_LINE_PERIOD_ORDER_MESSAGE, ["valid_to"])
    ctx.done()
    return self


class UpdateEmployeeRecurringLineSchema(ZodModel):
  """item_type is not patchable: changing kind means delete + recreate."""

  description: Annotated[ZString, min_len(1), max_len(200)] = OMIT
  amount: ZMoney = OMIT
  account_number: AccountNumber | None = None
  valid_from: IsoDate = OMIT
  valid_to: IsoDate | None = None
  metadata: dict[ZString, Any] = OMIT
  is_active: ZBool = OMIT

  @zod_refine
  def _refine(self) -> "UpdateEmployeeRecurringLineSchema":
    ctx = RefineCtx()
    if self.valid_from is not None and self.valid_to is not None and self.valid_to < self.valid_from:
      ctx.add(RECURRING_LINE_PERIOD_ORDER_MESSAGE, ["valid_to"])
    ctx.done()
    return self


# ── Salary runs and line items ───────────────────────────────────────────────────────────────────────────────


class CreateSalaryRunSchema(ZodModel):
  period_year: Annotated[ZInt, gte(2020), lte(2100)]
  period_month: Annotated[ZInt, gte(1), lte(12)]
  payment_date: IsoDate
  voucher_series: Annotated[ZString, _VOUCHER_SERIES] = "A"
  notes: Annotated[ZString, max_len(2000)] = OMIT
  # Avvikelseperiod: both or neither (pairing and the two-month cap are lib/salary/deviation-period.ts).
  deviation_period_start: IsoDate = OMIT
  deviation_period_end: IsoDate = OMIT


class CreateSalaryRunWithDefaultsSchema(ZodModel):
  """One-click variant for the dashboard route: the route resolves every default, so {} is a valid body."""

  period_year: Annotated[ZInt, gte(2020), lte(2100)] = OMIT
  period_month: Annotated[ZInt, gte(1), lte(12)] = OMIT
  payment_date: IsoDate = OMIT
  voucher_series: Annotated[ZString, regex(r"^[A-Z]$", "Verifikationsserie måste vara en bokstav A–Z")] = OMIT
  notes: Annotated[ZString, max_len(2000)] = OMIT
  deviation_period_start: IsoDate = OMIT
  deviation_period_end: IsoDate = OMIT


class AddEmployeeToRunSchema(ZodModel):
  employee_id: Uuid
  hours_worked: _NonNegative = OMIT


class CreateSalaryLineItemSchema(ZodModel):
  salary_run_employee_id: Uuid
  item_type: _ManualSalaryLineItemType
  description: Annotated[ZString, min_len(1), max_len(500)]
  quantity: ZNumber = OMIT
  unit_price: ZMoney = OMIT
  amount: ZMoney
  is_taxable: ZBool = True
  is_avgift_basis: ZBool = True
  is_vacation_basis: ZBool = True
  is_gross_deduction: ZBool = False
  is_net_deduction: ZBool = False
  account_number: AccountNumber = OMIT
  sort_order: ZInt = 0
  one_off_tax_percent: Annotated[ZNumber, gte(0), lte(100)] | None = None
  vacation_category: VacationCategorySchema | None = None
  vacation_saved_year: FiscalYearSchema | None = None


class UpdateSalaryLineItemSchema(ZodModel):
  """CreateSalaryLineItemSchema.partial().omit({salary_run_employee_id}). Zod 4 keeps .default() through
  .partial(), so the boolean flags and sort_order still default when absent."""

  item_type: _ManualSalaryLineItemType = OMIT
  description: Annotated[ZString, min_len(1), max_len(500)] = OMIT
  quantity: ZNumber = OMIT
  unit_price: ZMoney = OMIT
  amount: ZMoney = OMIT
  is_taxable: ZBool = True
  is_avgift_basis: ZBool = True
  is_vacation_basis: ZBool = True
  is_gross_deduction: ZBool = False
  is_net_deduction: ZBool = False
  account_number: AccountNumber = OMIT
  sort_order: ZInt = 0
  one_off_tax_percent: Annotated[ZNumber, gte(0), lte(100)] | None = None
  vacation_category: VacationCategorySchema | None = None
  vacation_saved_year: FiscalYearSchema | None = None


# ── Absence and worked days ──────────────────────────────────────────────────────────────────────────────────

type AbsenceTypeSchema = Literal["sick", "vab", "parental", "pregnancy", "care_relative", "study", "unpaid_leave", "other_leave"]
type _DayHours = Annotated[ZNumber, gt(0), lte(24)]
_FROM_AFTER_TO = "`from` måste vara före eller lika med `to`"


class UpsertAbsenceDaySchema(ZodModel):
  absence_date: IsoDate
  absence_type: AbsenceTypeSchema
  hours: _DayHours = 8
  notes: Annotated[ZString, max_len(2000)] = OMIT
  salary_run_employee_id: Uuid = OMIT


class _DateRange(ZodModel):
  from_: IsoDate = Field(alias="from")
  to: IsoDate

  @zod_refine
  def _refine(self) -> Any:
    ctx = RefineCtx()
    if not self.from_ <= self.to:
      ctx.add(_FROM_AFTER_TO, ["from"])
    ctx.done()
    return self


class AbsenceRangeQuerySchema(_DateRange):
  pass


# ── Employee opening balances (payroll cutover) ──────────────────────────────────────────────────────────────

type _Days40 = Annotated[ZNumber, gte(0), lte(40)]


def _empty_dict() -> dict[str, float]:
  return {}


def _utf16_prefix(value: str, units: int) -> str:
  """String#slice(0, units): the first UTF-16 code units (a split surrogate pair stays a lone surrogate)."""
  return value.encode("utf-16-le", "surrogatepass")[: 2 * units].decode("utf-16-le", "surrogatepass")


class _OpeningBalancesFields(ZodModel):
  cutover_date: IsoDate
  ytd_gross: _NonNegativeAmount = 0
  ytd_tax: _NonNegativeAmount = 0
  # Explicit null = the previous system could not export historical net pay ("Underlag saknas").
  ytd_net: _NonNegativeAmount | None = 0
  vacation_paid_days_remaining: _Days40 = 0
  vacation_days_taken_this_year: _Days40 = 0
  vacation_saved_days_by_year: dict[FiscalYearSchema, _Days40] = Field(default_factory=_empty_dict)
  opening_semester_liability: _NonNegativeAmount = 0
  opening_semester_liability_avgifter: _NonNegativeAmount = 0
  karens_periods_adjustment: Annotated[ZInt, gte(0), lte(10)] = 0
  # The day the vacation pools are struck per; omitted/null = the day before cutover_date.
  vacation_as_of_date: IsoDate | None = None
  vacation_unpaid_days_remaining: _Days40 = 0
  vacation_advance_days_remaining: _Days40 = 0
  vacation_extra_paid_days_remaining: _Days40 = 0
  # Förskottsskuld in SEK (Semesterlagen 29 a §), report only.
  opening_advance_vacation_debt: _NonNegativeAmount = 0

  @zod_refine
  def _refine(self) -> Any:
    ctx = RefineCtx()
    if self.vacation_as_of_date and self.vacation_as_of_date > self.cutover_date:
      ctx.add("vacation_as_of_date kan inte ligga efter cutover_date", ["vacation_as_of_date"])
    if not self.cutover_date.endswith("-01"):
      ctx.add("cutover_date måste vara den första dagen i en månad", ["cutover_date"])
    # Number(slice(0, 4)): NaN or 0 when cutover_date failed its format, as Zod still runs this refinement then.
    cutover_year = js_to_number(_utf16_prefix(self.cutover_date, 4))
    current_year = dt.date.today().year
    if cutover_year < current_year - 1 or cutover_year > current_year:
      ctx.add("cutover_date måste ligga i innevarande eller föregående år", ["cutover_date"])
    if self.ytd_tax > self.ytd_gross:
      ctx.add("ytd_tax kan inte överstiga ytd_gross", ["ytd_tax"])
    # Sparade dagar: max 5 years back, never the cutover year itself.
    # Object.keys: the year keys in JS's order (integer-like keys ascending), not insertion order.
    for year_key in js_key_order(self.vacation_saved_days_by_year):
      origin_year = js_to_number(year_key)
      if origin_year < cutover_year - 5 or origin_year > cutover_year - 1:
        ctx.add(
          f"Sparade dagar för {year_key}: ursprungsåret måste ligga inom 5 år före cutover ({js_number(cutover_year - 5)}-{js_number(cutover_year - 1)})",
          ["vacation_saved_days_by_year", year_key],
        )
    ctx.done()
    return self


class OpeningBalancesFieldsSchema(_OpeningBalancesFields):
  """Body for the per-employee PUT (employee id comes from the path)."""


class _EmployeeId(ZodModel):
  employee_id: Uuid


class OpeningBalancesItemSchema(_OpeningBalancesFields, _EmployeeId):
  """One item in the bulk PUT (employee id inline)."""


class OpeningBalancesBulkSchema(ZodModel):
  items: Annotated[list[OpeningBalancesItemSchema], min_len(1), max_len(200)]


_SHIFT_PAIR = "Ange både start- och sluttid eller låt båda vara tomma"


class UpsertWorkedDaySchema(ZodModel):
  work_date: IsoDate
  hours: _DayHours = 8
  notes: Annotated[ZString, max_len(2000)] = OMIT
  salary_run_employee_id: Uuid = OMIT
  # Optional shift window for the shift-premium engine (default 08:00-17:00): both or neither.
  start_time: TimeString = OMIT
  end_time: TimeString = OMIT

  @zod_refine
  def _refine(self) -> "UpsertWorkedDaySchema":
    ctx = RefineCtx()
    if (self.start_time is None) != (self.end_time is None):
      ctx.add(_SHIFT_PAIR, ["start_time"])
    ctx.done()
    return self


class WorkedHoursRangeQuerySchema(_DateRange):
  pass


class BatchUpsertWorkedDaysSchema(ZodModel):
  # 100-row sanity cap: typical use is one pay period (~22 weekdays).
  dates: Annotated[list[IsoDate], min_len(1), max_len(100)]
  hours: _DayHours = 8
  notes: Annotated[ZString, max_len(2000)] = OMIT
  salary_run_employee_id: Uuid = OMIT
  start_time: TimeString = OMIT
  end_time: TimeString = OMIT

  @zod_refine
  def _refine(self) -> "BatchUpsertWorkedDaysSchema":
    ctx = RefineCtx()
    if (self.start_time is None) != (self.end_time is None):
      ctx.add(_SHIFT_PAIR, ["start_time"])
    ctx.done()
    return self


class AttachDocumentSchema(ZodModel):
  document_id: Uuid


class LinkDocumentSchema(ZodModel):
  journal_entry_id: Uuid
  journal_entry_line_id: Uuid = OMIT
  inbox_item_id: Uuid = OMIT
  transaction_id: Uuid = OMIT


class UnderlagImportPreviewSchema(ZodModel):
  """Underlag import preview: filenames only, never file contents; the year is required."""

  file_names: Annotated[list[Annotated[ZString, min_len(1), max_len(400)]], min_len(1), max_len(2000)]
  fiscal_period_id: Uuid


# Upper bound on per-employee override values (10 MSEK catches an extra zero).
SALARY_OVERRIDE_MAX = 10_000_000
type _Override = Annotated[ZMoney, gte(0), lte(SALARY_OVERRIDE_MAX)]


class SalaryEmployeeOverrideSchema(ZodModel):
  """Per-employee override on a salary run: null clears, absent leaves unchanged, a reason is required with any
  non-null override (the DB CHECK too)."""

  # Per-run monthly salary while the run is a draft; 0 is an intentional nollkörning, no reason needed.
  monthly_salary: _Override = OMIT
  # Skatteavdrag in whole kronor (SFF 2011:1261 22 kap. 1 §).
  tax_withheld_override: Annotated[ZMoney, int_check("Skatteavdrag anges i hela kronor (öretal bortfaller)"), gte(0), lte(SALARY_OVERRIDE_MAX)] | None = None
  avgifter_amount_override: _Override | None = None
  avgifter_basis_override: _Override | None = None
  reason: Annotated[ZString, min_len(1), max_len(500)] | None = None

  @zod_refine
  def _refine(self) -> "SalaryEmployeeOverrideSchema":
    ctx = RefineCtx()
    has_override = any(v is not None for v in (self.tax_withheld_override, self.avgifter_amount_override, self.avgifter_basis_override))
    if has_override and (self.reason is None or js_trim(self.reason) == ""):
      ctx.add("Ange en anledning till justeringen (krävs av BFL för manuella skattejusteringar)", ["reason"])
    ctx.done()
    return self
