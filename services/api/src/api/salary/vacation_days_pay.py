"""Pay derived from vacation days taken (port of src/lib/salary/vacation-days-pay.ts, ported early by salary.delta.08).

A vacation payslip line holds days off (quantity) and which days they are (vacation_category). This module prices the
days of every vacation line that carries no amount; a line with an amount is the operator's own pricing (a
kollektivavtal may deviate, Semesterlagen 2 a §) and is left as it is.

- sammalöneregeln (16 a §): the monthly salary runs on; a semestertillägg per paid day of the employee's rate of the
  månadslön at the employment degree.
- procentregeln (16 b §, 22 §): the salary for the days goes (one dagslön per day off) and the semesterlön comes: per
  paid day, the rate of the previous year's semesterlönegrundande lön over the paid days earned in it. Hourly pay gets
  the semesterlön only.
- obetalda dagar (8 §): one dagslön per day off, monthly pay only.
- förskott: the monthly salary runs on, nothing is derived.

Paid days, not days off, carry the tillägg and the semesterlön (a short week's day off uses more than one, 12 a §); a
deduction is per day off. Whatever cannot be priced from the law and the data is refused with a reason that says what
to do, never priced by a guess. Computed on the TS's doubles.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso
from api.common.format import intl_decimal
from api.common.js_json import js_number
from api.money import round_ore_double, sum_ore, to_double
from api.salary.calculated_line_items import is_calculated_line
from api.salary.rows import attempt, json_rows
from api.salary.vacation_ledger import paid_days_earned_in
from api.salary.vacation_net_days import round_paid_days
from api.salary.vacation_pay_rate import resolve_vacation_pay_rate
from api.salary.vacation_year import get_vacation_year_bounds, get_vacation_year_start
from api.salary.variable_vacation_pay import DUE_STATUSES, previous_vacation_year_start, vacation_year_label


@dataclass(frozen=True, slots=True)
class VacationPayReason:
  """A reason in both languages: Swedish for the person, English for an agent."""

  sv: str
  en: str


def _double(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


def is_days_only_vacation_line(line: Mapping[str, Any]) -> bool:
  """True for a vacation line the calculation prices: entered by hand, days in quantity, no amount."""
  if line.get("item_type") != "vacation" or is_calculated_line(dict(line)):
    return False
  return _double(line.get("quantity")) > 0 and _double(line.get("amount")) == 0


@dataclass(slots=True)
class VacationDaysOff:
  """Days off per kind. paid also counts lines without a category; extra_paid are paid days above the statutory 25, in
  the same pool; saved are valued as earned in the most recent intjänandeår (22 §)."""

  paid: float = 0
  extra_paid: float = 0
  saved: float = 0
  unpaid: float = 0
  advance: float = 0


def vacation_days_off(lines: Sequence[Mapping[str, Any]]) -> VacationDaysOff:
  days = VacationDaysOff()
  for line in lines:
    if not is_days_only_vacation_line(line):
      continue
    category = line.get("vacation_category")
    kind = category if category in ("extra_paid", "saved", "unpaid", "advance") else "paid"
    setattr(days, kind, round_paid_days(getattr(days, kind) + _double(line["quantity"])))
  return days


def paid_like_days_off(days: VacationDaysOff) -> float:
  """Days off that are paid vacation: betalda, extra betalda and sparade."""
  return round_paid_days(days.paid + days.extra_paid + days.saved)


@dataclass(frozen=True, slots=True)
class ProcentregelnBasisPayslip:
  """One of the employee's payslips. vacation_basis is the semesterunderlag it accrued on, None when it was not
  calculated under procentregeln."""

  salary_run_id: str
  payment_date: str
  status: str
  vacation_basis: float | None


def procentregeln_basis_from_breakdown(breakdown: Any) -> float | None:
  """The input of the stored breakdown's "Semesteravsättning (procentregeln ...)" step, the figure the 2920 accrual was
  booked from."""
  steps = breakdown.get("steps") if isinstance(breakdown, Mapping) else None
  for step in steps if isinstance(steps, list) else []:
    label = step.get("label") if isinstance(step, Mapping) else None
    if isinstance(label, str) and label.startswith("Semesteravsättning (procentregeln"):
      basis = (step.get("input") or {}).get("vacation_basis")
      return to_double(basis) if isinstance(basis, int | float) and not isinstance(basis, bool) else None
  return None


@dataclass(frozen=True, slots=True)
class ProcentregelnDayValue:
  """One paid day: per_day = rate x base / earned_days, in the year the base is taken from."""

  year_start: str
  year_label: str
  base: float
  rate: float
  earned_days: float
  payslips: int
  per_day: float


def _months_between(from_iso: str, to_iso: str) -> list[str]:
  first, last = (int(iso[0:4]) * 12 + int(iso[5:7]) - 1 for iso in (from_iso, to_iso))
  return [f"{n // 12}-{n % 12 + 1:02d}" for n in range(first, last + 1)]


def _describe_months(months: Sequence[str], lang: Literal["sv", "en"]) -> str:
  if len(months) <= 3:
    return ", ".join(months)
  if lang == "sv":
    return f"{len(months)} månader mellan {months[0]} och {months[-1]}"
  return f"{len(months)} months between {months[0]} and {months[-1]}"


_PRICE_IT_YOURSELF_SV = (
  "Ange semesterlönen själv på semesterraden (belopp, eller antal och à-pris), eller registrera dagarna som obetalda eller förskott, och beräkna om."
)
_PRICE_IT_YOURSELF_EN = (
  "Put the semesterlön on the vacation line yourself (amount, or quantity and unit_price), or register the days as unpaid or advance, then calculate again."
)


def procentregeln_day_value(
  *,
  payment_date: str,
  basis: str,
  employment_start: str,
  employment_end: str | None,
  vacation_days_per_year: float,
  vacation_pay_rate: float | None,
  payslips: Sequence[ProcentregelnBasisPayslip],
) -> ProcentregelnDayValue | VacationPayReason:
  """What one paid vacation day is worth under procentregeln for a payslip paid on `payment_date`, or why it is not
  known (Semesterlagen 16 b §, 7 §, 22 §).

  The base year is the vacation year before the payment date's: the intjänandeår on the statutory basis, the previous
  calendar year on the calendar basis, which has to be a whole year of employment. Known only when a due payslip
  calculated under procentregeln exists for every month the employee was employed."""
  year_start = previous_vacation_year_start(get_vacation_year_start(payment_date, basis))
  year_end = get_vacation_year_bounds(year_start)["end"]
  year_label = vacation_year_label(year_start, basis)
  year_name = f"året {year_label}" if basis == "calendar" else f"intjänandeåret {year_label}"
  year_name_en = f"the year {year_label}" if basis == "calendar" else f"the earning year {year_label}"

  employed_from = max(employment_start, year_start)
  last_day = add_days_iso(year_end, -1)
  employed_to = employment_end if employment_end and employment_end < last_day else last_day

  earned_days = 0 if employed_from > employed_to else paid_days_earned_in(year_start, year_end, vacation_days_per_year, employment_start)
  if not earned_days > 0:
    return VacationPayReason(
      sv=f"inga betalda semesterdagar är intjänade under {year_name} (anställd från {employment_start}), "
      + "så dagarna kan inte betalas med semesterlön (Semesterlagen 7 §). Registrera dem som obetalda eller förskott, "
      + "eller ange beloppet på semesterraden, och beräkna om.",
      en=f"no paid vacation days were earned in {year_name_en} (employed from {employment_start}), so the days carry no "
      + "semesterlön (Semesterlagen 7 §). Register them as unpaid or advance, or put the amount on the vacation line, then calculate again.",
    )
  if basis == "calendar" and employment_start > year_start:
    return VacationPayReason(
      sv=f"semesterlönen enligt procentregeln räknas på {year_name}, men den anställde var inte anställd hela året "
      + f"(från {employment_start}). Med sammanfallande semesterår avgör avtalet hur dagarna värderas. {_PRICE_IT_YOURSELF_SV}",
      en=f"procentregeln semesterlön is valued on {year_name_en}, but the employee was not employed the whole year "
      + f"(from {employment_start}). With a sammanfallande semesterår the agreement decides how the days are valued. {_PRICE_IT_YOURSELF_EN}",
    )

  counted = [p for p in payslips if p.status in DUE_STATUSES and year_start <= p.payment_date < year_end]
  paid_months = {p.payment_date[:7] for p in counted}
  missing = [month for month in _months_between(employed_from, employed_to) if month not in paid_months]
  if missing:
    return VacationPayReason(
      sv=f"semesterlönen enligt procentregeln är 12 % av lönen under {year_name} (Semesterlagen 16 b §), "
      + f"men Fortknox saknar godkända lönebesked för {_describe_months(missing, 'sv')}. {_PRICE_IT_YOURSELF_SV}",
      en=f"procentregeln semesterlön is 12 % of the pay of {year_name_en} (Semesterlagen 16 b §), but Fortknox has no "
      + f"approved, paid or booked payslip for {_describe_months(missing, 'en')}. {_PRICE_IT_YOURSELF_EN}",
    )
  other_rule = sorted({p.payment_date[:7] for p in counted if p.vacation_basis is None})
  if other_rule:
    return VacationPayReason(
      sv=f"semesterlönen enligt procentregeln bygger på lönen under {year_name}, men lönebeskeden för "
      + f"{_describe_months(other_rule, 'sv')} beräknades inte enligt procentregeln. {_PRICE_IT_YOURSELF_SV}",
      en=f"procentregeln semesterlön rests on the pay of {year_name_en}, but the payslips of {_describe_months(other_rule, 'en')} "
      + f"were not calculated under procentregeln. {_PRICE_IT_YOURSELF_EN}",
    )

  base = to_double(sum_ore([p.vacation_basis or 0 for p in counted]))
  rate = resolve_vacation_pay_rate(vacation_days_per_year, vacation_pay_rate)
  return ProcentregelnDayValue(
    year_start=year_start,
    year_label=year_label,
    base=base,
    rate=rate,
    earned_days=earned_days,
    payslips=len(counted),
    per_day=round_ore_double((rate * base) / earned_days),
  )


async def load_procentregeln_basis_payslips(
  session: AsyncSession, *, company_id: Any, employee_ids: Sequence[str], from_: str, to: str, exclude_run_id: str | None = None
) -> dict[str, list[ProcentregelnBasisPayslip]]:
  """The given employees' payslips paid in [from_, to), reduced to their procentregeln semesterunderlag. A failed read
  raises."""
  by_employee: dict[str, list[ProcentregelnBasisPayslip]] = {}
  if not employee_ids:
    return by_employee
  result = await attempt(
    session,
    """
      SELECT sre.employee_id, sre.calculation_breakdown, r.id AS run_id, r.payment_date, r.status
      FROM salary_run_employees sre
      JOIN salary_runs r ON r.id = sre.salary_run_id
      WHERE sre.company_id = :c AND sre.employee_id = ANY(CAST(CAST(:e AS text[]) AS uuid[]))
        AND r.payment_date >= CAST(:s AS text)::date AND r.payment_date < CAST(:t AS text)::date
      ORDER BY sre.id
    """,
    {"c": company_id, "e": list(employee_ids), "s": from_, "t": to},
  )
  if result.error is not None:
    raise result.error
  for row in json_rows(result):
    if row["run_id"] == exclude_run_id:
      continue
    by_employee.setdefault(row["employee_id"], []).append(
      ProcentregelnBasisPayslip(row["run_id"], row["payment_date"], row["status"], procentregeln_basis_from_breakdown(row["calculation_breakdown"]))
    )
  return by_employee


type VacationPayRowKind = Literal["semestertillagg", "semesterloneavdrag", "semesterlon", "obetald_semester"]

# On the payslip after the semesterersättning rows (50, 51).
_SORT_ORDER: dict[VacationPayRowKind, int] = {"semesterloneavdrag": 52, "semesterlon": 53, "semestertillagg": 54, "obetald_semester": 55}


@dataclass(frozen=True, slots=True)
class DerivedVacationPayRow:
  """A row the calculation writes for the days (item_type vacation, calculation_source vacation_pay).

  is_deduction marks the rows that take back salary: they enter the procentregeln base (pay never earned) and are
  gross deductions, so the booking carries them on the employee's salary account as it does the sick rows."""

  kind: VacationPayRowKind
  description: str
  amount: float
  is_deduction: bool

  @property
  def sort_order(self) -> int:
    return _SORT_ORDER[self.kind]


@dataclass(frozen=True, slots=True)
class VacationDaysPay:
  rows: list[DerivedVacationPayRow]
  steps: list[dict[str, Any]]


def _swedish_number(n: float, decimals: int) -> str:
  return intl_decimal(n, minimum_fraction_digits=decimals, maximum_fraction_digits=decimals).replace("\u00a0", " ").replace("\u202f", " ")


def _kr(n: float) -> str:
  return f"{_swedish_number(n, 2)} kr"


def _pct(rate: float) -> str:
  return js_number(round_ore_double(rate * 10000) / 100).replace(".", ",", 1) + " %"


def _day_count(n: float) -> str:
  return js_number(n) if float(n).is_integer() else _swedish_number(n, 2).rstrip("0").removesuffix(",")


def _days_text(n: float) -> str:
  return f"{_day_count(n)} {'dag' if n == 1 else 'dagar'}"


_SAMMALONE_HOURLY = VacationPayReason(
  sv="sammalöneregeln gäller bara lön bestämd per vecka eller månad, och en timavlönad har ingen månadslön att räkna "
  + "semestertillägget på (Semesterlagen 16 § andra stycket 1). Byt semesterregel till procentregeln eller ange beloppet "
  + "på semesterraden, och beräkna om.",
  en="sammalöneregeln applies only to pay set per week or month, and an hourly employee has no monthly salary to take the "
  + "semestertillägg from (Semesterlagen 16 § second paragraph 1). Switch the vacation rule to procentregeln or put the amount "
  + "on the vacation line, then calculate again.",
)
_HOURLY_ADVANCE = VacationPayReason(
  sv="förskottssemester betyder att den ordinarie lönen löper under ledigheten, men en timavlönad har ingen lön som löper. "
  + "Ange beloppet för förskottsdagarna på semesterraden, och beräkna om.",
  en="förskottssemester means the ordinary salary runs on through the leave, but an hourly employee has no salary that runs on. "
  + "Put the amount for the advance days on the vacation line, then calculate again.",
)
_ALREADY_PAID_AS_COMPENSATION = VacationPayReason(
  sv="semesterlönen betalas redan ut som semesterersättning med varje lön, så ledigheten är utan lön. "
  + "Registrera dagarna som obetalda, eller ange beloppet på semesterraden, och beräkna om.",
  en="the vacation pay is already paid out as semesterersättning with every salary, so the leave itself is unpaid. "
  + "Register the days as unpaid, or put the amount on the vacation line, then calculate again.",
)


def derive_vacation_days_pay(
  *,
  vacation_rule: str,
  salary_type: str,
  monthly_salary: float,
  semestertillagg_rate: float | None,
  daily_divisor: float,
  paid_days_per_day_off: float,
  days: VacationDaysOff,
  procentregeln_value: ProcentregelnDayValue | VacationPayReason | None = None,
) -> VacationDaysPay | VacationPayReason:
  """The rows and breakdown steps for one payslip's days-only vacation lines, or the reason they cannot be priced.
  monthly_salary is the månadslön at the employment degree (ignored for hourly pay); procentregeln_value is needed only
  under procentregeln with paid days."""
  hourly = salary_type == "hourly"
  days_off = paid_like_days_off(days)
  paid_days = round_paid_days(days_off * (paid_days_per_day_off if paid_days_per_day_off > 0 else 1))
  monthly = 0.0 if hourly else round_ore_double(monthly_salary or 0)
  divisor = daily_divisor if daily_divisor > 0 else 21
  daily_rate = round_ore_double(monthly / divisor)
  # On a short week the paid days differ from the days off (12 a §): both are named so the count can be checked.
  paid_days_text = _days_text(paid_days) if paid_days == days_off else f"{_day_count(paid_days)} betalda dagar ({_day_count(days_off)} lediga)"
  extra_inputs = {
    **({"extra_paid_days_off": days.extra_paid} if days.extra_paid > 0 else {}),
    **({"saved_days_off": days.saved} if days.saved > 0 else {}),
  }
  rows: list[DerivedVacationPayRow] = []
  steps: list[dict[str, Any]] = []

  def push(row: DerivedVacationPayRow, *, label: str, formula: str, input_: dict[str, Any]) -> None:
    if row.amount == 0:
      return
    rows.append(row)
    steps.append({"label": label, "formula": formula, "input": input_, "output": row.amount})

  def deduct(kind: VacationPayRowKind, name: str, day_count: float, *, label: str, formula: str) -> None:
    push(
      DerivedVacationPayRow(kind, f"{name} {_days_text(day_count)} × {_kr(daily_rate)}", -round_ore_double(daily_rate * day_count), is_deduction=True),
      label=label,
      formula=formula,
      input_={"days_off": day_count, "monthly_salary": monthly, "daily_divisor": divisor, "daily_rate": daily_rate},
    )

  if vacation_rule == "sammaloneregeln":
    if hourly and (days_off > 0 or days.advance > 0):
      return _SAMMALONE_HOURLY
    if days_off > 0:
      rate = _double(semestertillagg_rate)
      per_day = round_ore_double(monthly * rate)
      push(
        DerivedVacationPayRow(
          "semestertillagg",
          f"Semestertillägg {paid_days_text} × {_kr(per_day)} ({_pct(rate)} av {_kr(monthly)})",
          round_ore_double(per_day * paid_days),
          is_deduction=False,
        ),
        label=f"Semestertillägg (Semesterlagen 16 a §, {_pct(rate)})",
        formula="betalda semesterdagar × månadslön × semestertillägg; månadslönen löper under semestern",
        input_={
          "days_off": days_off,
          "paid_days_per_day_off": paid_days_per_day_off,
          "paid_days": paid_days,
          "monthly_salary": monthly,
          "semestertillagg_rate": rate,
          "per_day": per_day,
          **extra_inputs,
        },
      )
  elif vacation_rule == "procentregeln":
    if hourly and days.advance > 0:
      return _HOURLY_ADVANCE
    if days_off > 0:
      value = procentregeln_value
      if value is None:
        raise ValueError("procentregeln_value is required for procentregeln paid days")
      if isinstance(value, VacationPayReason):
        return value
      if not hourly:
        deduct(
          "semesterloneavdrag",
          "Semesterlöneavdrag",
          days_off,
          label="Semesterlöneavdrag (procentregeln)",
          formula="semesterdagar × dagslön (månadslön / dagdivisor); semesterlönen ersätter lönen för dagarna",
        )
      push(
        DerivedVacationPayRow(
          "semesterlon",
          f"Semesterlön {paid_days_text} × {_kr(value.per_day)} "
          + f"({_pct(value.rate)} av {_kr(value.base)} / {_days_text(value.earned_days)}, {value.year_label})",
          round_ore_double(value.per_day * paid_days),
          is_deduction=False,
        ),
        label=f"Semesterlön (Semesterlagen 16 b §, {_pct(value.rate)})",
        formula="betalda semesterdagar × semesterlöneprocent × semesterlönegrundande lön / intjänade betalda dagar",
        input_={
          "paid_days": paid_days,
          "paid_days_per_day_off": paid_days_per_day_off,
          "rate": value.rate,
          "vacation_basis": value.base,
          "earned_days": value.earned_days,
          "earning_year": value.year_label,
          "payslips": value.payslips,
          "per_day": value.per_day,
          **extra_inputs,
        },
      )
  elif vacation_rule == "semesterersattning" and (days_off > 0 or days.advance > 0):
    return _ALREADY_PAID_AS_COMPENSATION

  if vacation_rule in ("sammaloneregeln", "procentregeln") and days.advance > 0:
    steps.append(
      {
        "label": "Förskottssemester",
        "formula": "månadslönen löper under ledigheten; inget semestertillägg eller semesterlön räknas fram för förskottsdagar",
        "input": {"days_off": days.advance},
        "output": None,
      }
    )
  if not hourly and days.unpaid > 0:
    deduct(
      "obetald_semester",
      "Obetald semester",
      days.unpaid,
      label="Obetald semester (Semesterlagen 8 §)",
      formula="obetalda semesterdagar × dagslön (månadslön / dagdivisor)",
    )
  return VacationDaysPay(rows, steps)
