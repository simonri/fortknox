"""Company-level payroll calculation conventions, beräkningsprinciper (port of src/lib/salary/calculation-policy.ts,
ported early by salary.api.01).

Swedish law fixes WHAT is paid (SjLL 6 § sjuklön at 80 %, one karensavdrag per sjuklöneperiod; SemL 16-17 §§
semesterlön; SFL 11 kap. skatteavdrag) but leaves HOW a monthly salary becomes a day, an hour or a partial month to
the employment contract and the kollektivavtal. Each convention is an explicit opt-in whose first option is the
default and the historical engine behaviour, so a company that never chose calculates as before.

Stored on company_settings.salary_calculation_policy and snapshotted into salary_runs.calculation_params at
calculate, so a run keeps the conventions it was calculated with. The meaning of every option is documented on the
TS's SALARY_CALCULATION_POLICY_OPTIONS:

- partial_month: workdays (månadslön × arbetsdagar i anställning / arbetsdagar i perioden) or annual_calendar_days
  (round(månadslön × 12 / 365) × kalenderdagar i anställning; a full month pays the full salary).
- sick_rate: daily_divisor (månadslön / dagdivisor, weighted by hours) or annual_hourly (timlön = månadslön × 12 /
  (52 × veckoarbetstid), sjuklön 80 % of it per absent hour).
- long_leave: workdays (one daily rate per absent day) or calendar_after_five_workdays (an episode over five
  working days is priced per calendar day at månadslön × 12 / 365; a whole month deducts the monthly salary; sick
  day 15+ always at the calendar rate; five-day schedules only).
- leave_context: all_registered or through_deviation_end (which registered absence decides an episode's length).
- net_rounding: up (never underpays; the öre books as a 3740 debit) or nearest (can be negative; a 3740 credit).
- one_off_tax_rounding: truncate (öretal bortfaller, SFL 22 kap. 1 §) or nearest (compatibility).
- vacation_day_value: what one paid semesterdag is worth under sammalöneregeln when the semesterlöneskuld is valued:
  daily_divisor (månadslön / dagdivisor over the paid days a day off uses) or percent_4_6 (4,6 % of the månadslön per
  paid day, the market's value). Not a pay rule.
"""

from typing import Any, Literal, get_args

from pydantic import ConfigDict

from api.common.zod import OMIT, ZodModel, safe_parse, zod_output

type PartialMonth = Literal["workdays", "annual_calendar_days"]
type SickRate = Literal["daily_divisor", "annual_hourly"]
type LongLeave = Literal["workdays", "calendar_after_five_workdays"]
type LeaveContext = Literal["all_registered", "through_deviation_end"]
type NetRounding = Literal["up", "nearest"]
type OneOffTaxRounding = Literal["truncate", "nearest"]
type VacationDayValue = Literal["daily_divisor", "percent_4_6"]

# Allowed values per convention. The FIRST value is the default and the historical engine behaviour.
SALARY_CALCULATION_POLICY_OPTIONS: dict[str, tuple[str, ...]] = {
  "partial_month": get_args(PartialMonth.__value__),
  "sick_rate": get_args(SickRate.__value__),
  "long_leave": get_args(LongLeave.__value__),
  "leave_context": get_args(LeaveContext.__value__),
  "net_rounding": get_args(NetRounding.__value__),
  "one_off_tax_rounding": get_args(OneOffTaxRounding.__value__),
  "vacation_day_value": get_args(VacationDayValue.__value__),
}

type SalaryCalculationPolicyKey = Literal[
  "partial_month", "sick_rate", "long_leave", "leave_context", "net_rounding", "one_off_tax_rounding", "vacation_day_value"
]

SALARY_CALCULATION_POLICY_KEYS: tuple[str, ...] = tuple(SALARY_CALCULATION_POLICY_OPTIONS)

type SalaryCalculationPolicy = dict[str, str]


class SalaryCalculationPolicySchema(ZodModel):
  """Full policy (z.object(...).strict()): every key present; the defaults reproduce the historical engine."""

  model_config = ConfigDict(extra="forbid")

  partial_month: PartialMonth = "workdays"
  sick_rate: SickRate = "daily_divisor"
  long_leave: LongLeave = "workdays"
  leave_context: LeaveContext = "all_registered"
  net_rounding: NetRounding = "up"
  one_off_tax_rounding: OneOffTaxRounding = "truncate"
  vacation_day_value: VacationDayValue = "daily_divisor"


class SalaryCalculationPolicyPatchSchema(ZodModel):
  """PATCH shape: any subset of the conventions, no defaults, so one key sent cannot silently reset the others."""

  model_config = ConfigDict(extra="forbid")

  partial_month: PartialMonth = OMIT
  sick_rate: SickRate = OMIT
  long_leave: LongLeave = OMIT
  leave_context: LeaveContext = OMIT
  net_rounding: NetRounding = OMIT
  one_off_tax_rounding: OneOffTaxRounding = OMIT
  vacation_day_value: VacationDayValue = OMIT


def parse_policy(value: Any) -> SalaryCalculationPolicy:
  """SalaryCalculationPolicySchema.parse(value) as the plain object Zod returns."""
  result = safe_parse(SalaryCalculationPolicySchema, value)
  if not result.success:
    raise ValueError(result.error)
  return zod_output(result.data)


DEFAULT_SALARY_CALCULATION_POLICY: SalaryCalculationPolicy = parse_policy({})


def vacation_day_value_policy_from(stored: Any) -> VacationDayValue:
  """The company's vacation_day_value from a stored policy object; anything missing or unknown reads the default, so a
  valuation never fails on a policy the strict parser would refuse."""
  return "percent_4_6" if isinstance(stored, dict) and stored.get("vacation_day_value") == "percent_4_6" else "daily_divisor"
