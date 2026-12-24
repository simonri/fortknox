"""Area c of the payroll scenario catalogue, kollektivavtal scenarios: OB and övertid premiums (amount forms percent of
timlön / månadslön-divisor / kr per hour, validity dates) and agreement sick pay (port of Accounted's
src/lib/salary/__tests__/scenarios/agreements.scenarios.ts).

The premium scenarios run against compute_premium_lines (api.salary.shift_premium_engine): each rule carries its
`engine` encoding, the shift_premium_rules rows a company would enter for it (one row per clock window). The engine
awards every worked minute to one rule (priority, then rate per hour) and treats övertid as a window like OB: it does
not know which worked hours are beyond the schedule. A scenario that runs here therefore runs under that window model,
with the registered worked shift being the overtime hours; one that needs the engine to tell ordinary from overtime
hours stays todo (AG-04, AG-16). The timlön paid for an overtime hour (kind overtime_hourly_pay) is pay for the hour,
not a premium rule: it has no engine encoding and the runner compares the premium lines only.

Every rate, window and date was checked against the agreement text; the citation names the agreement, section and
printed page, plus the line of the plain-text extract (e.g. handels_da.txt:1395).

Rounding: no agreement here prescribes one. The expectation rounds each rate per hour to öre (the à-pris a payslip
prints) and each line to öre. The two karens comparisons (AG-13, AG-14) run today under the existing sick_rate =
annual_hourly convention, within a stated tolerance.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal

from api.money import round_ore_double
from api.tests.salary.scenarios.catalogue import SRC, Anchor, Scenario, SourceRef
from api.tests.salary.scenarios.formulas import add_days, calendar_days, ceil_half_hours, dates_between, overlap_hours, weekday
from api.tests.salary.scenarios.harness import AbsenceInputs, EmployeeSpec, PayPeriod, PayslipInputs, sick_day

type AmountForm = Literal["percent_of_hourly", "monthly_divisor", "kr_per_hour"]


@dataclass(frozen=True, slots=True)
class Window:
  """ISO weekdays (1 = Monday) and a clock window; an end at or before the start runs past midnight."""

  days: tuple[int, ...]
  start: str
  end: str


@dataclass(frozen=True, slots=True)
class EngineEncoding:
  """priority: higher wins a minute, equal priority goes to the higher rate per hour. hourly_divisor: for
  percent_of_hourly, the agreement's timlön divisor of the full-time månadslön (numeric(7,2))."""

  item_type: str
  windows: tuple[Window, ...]
  priority: int = 0
  hourly_divisor: float | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class AgreementRule:
  """value is a percent (50 = 50 %), a divisor (480) or kronor per hour (26.79); hourly_basis says how the timlön of
  percent_of_hourly is derived; when gives the days and clock window as the agreement words them; time_rounding is the
  agreement's rounding of worked time, when it has one.

  engine is the rule as shift_premium_rules rows (compute_premium_lines): one row per clock window, the same form,
  value and validity. None on overtime_hourly_pay (the hour's timlön is not a premium rule)."""

  id: str
  kind: Literal["ob", "overtime_premium", "overtime_hourly_pay"]
  label: str
  form: AmountForm
  value: float
  when: str
  source: SourceRef
  hourly_basis: str | None = None
  valid_from: str | None = None
  valid_to: str | None = None
  time_rounding: Literal["started_half_hour"] | None = None
  engine: EngineEncoding | None = None


MON_FRI = (1, 2, 3, 4, 5)
EVERY_DAY = (1, 2, 3, 4, 5, 6, 7)


@dataclass(frozen=True, slots=True)
class Shift:
  """An end at or before the start runs past midnight."""

  date: str
  start: str
  end: str
  kind: Literal["ordinary", "overtime"]


@dataclass(frozen=True, slots=True)
class DateRange:
  start: str
  end: str


@dataclass(frozen=True, slots=True, kw_only=True)
class PremiumInputs:
  agreement: str
  monthly_salary: float
  hours_per_week: float
  period: DateRange
  shifts: Sequence[Shift]
  rules: Sequence[AgreementRule]


@dataclass(frozen=True, slots=True)
class PremiumLine:
  rule: str
  date: str
  hours: float
  rate_per_hour: float
  amount: float


@dataclass(frozen=True, slots=True)
class NotPaid:
  rule: str
  date: str
  hours: float
  reason: str


@dataclass(frozen=True, slots=True)
class PremiumExpected:
  """not_paid: premiums the agreement says are NOT paid on these hours, so an engine that pays them is wrong."""

  lines: Sequence[PremiumLine]
  total: float
  not_paid: Sequence[NotPaid]


@dataclass(frozen=True, slots=True, kw_only=True)
class SickTopUpInputs:
  """first_sick_day opens the sjukperiod, day 15 onward is the agreement's; first_day..last_day are the days of the pay
  period on day 15 or later (calendar days, weekends included)."""

  agreement: str
  monthly_salary: float
  prisbasbelopp: float
  first_sick_day: str
  first_day: str
  last_day: str
  employed_at_least_one_year: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class SickTopUpExpected:
  """last_sick_pay_day: the last calendar day of the sjukperiod the agreement pays sjuklön for."""

  ceiling_monthly: float
  deduction_per_day: float
  full_calendar_day: float
  top_up_per_day: float
  days: int
  total_deduction: float
  total_top_up: float
  last_sick_pay_day: int


@dataclass(frozen=True, slots=True, kw_only=True)
class KarensCompareInputs:
  payslip: PayslipInputs
  monthly_salary: float
  hours_per_week: float
  sick_hours: float


@dataclass(frozen=True, slots=True)
class KarensCompareExpected:
  """tolerance_sek: the allowed engine deviation; the agreements do not say when to round, the engine rounds the timlön
  to öre first."""

  teknik: float
  almega: float
  tolerance_sek: float


type AgreementScenario = (
  Scenario[PremiumInputs, PremiumExpected] | Scenario[SickTopUpInputs, SickTopUpExpected] | Scenario[KarensCompareInputs, KarensCompareExpected]
)


# Sources (agreement extracts)

ALMEGA = "Almega Tjänsteförbunden, Serviceföretagen Tjänstemannaavtalet 2025-04-01 to 2027-03-31"
TEKNIK = "Teknikavtalet Unionen/Sveriges Ingenjörer/Ledarna 2025-04-01 to 2027-03-31"
HANDELS = "Detaljhandelsavtalet Svensk Handel/Handels 2025-04-01 to 2027-03-31"
GRONA = "Gröna Riksavtalet Visita/HRF 2025-04-01 to 2027-03-31"
BYGG = "Byggavtalet Byggföretagen/Byggnads 2025-05-01 to 2027-04-30"


class S:
  almega_ob = SourceRef(
    "agreement",
    ALMEGA,
    at="§ 7.1 Förskjuten arbetstid; almega_service.txt:497-524",
    quote=(
      "Kvälls- och nattetid från kl 18 till kl 06: månadslönen/480; Sön- och helgdagstid från kl 06 lördag ...: månadslönen/300; Storhelgstid ... från "
      + "kl 06 midsommarafton ...: månadslönen/150"
    ),
  )
  almega_no_overlap = SourceRef(
    "agreement", ALMEGA, at="§ 7.1; almega_service.txt:529", quote="Ersättning för förskjuten arbetstid och övertidsersättning kan ej utges samtidigt."
  )
  almega_overtime = SourceRef(
    "agreement",
    ALMEGA,
    at="§ 5.3.2; almega_service.txt:393-424",
    quote=(
      "för övertidsarbete kl 06-20 helgfria måndagar-fredagar månadslönen/94; för övertidsarbete på annan tid månadslönen/72 ... divisorerna justerats "
      + "så att de inbegriper semesterlön"
    ),
  )
  almega_sick15 = SourceRef(
    "agreement",
    ALMEGA,
    at="§ 10.3.6 and 10.3.7; almega_service.txt:1041-1100",
    quote=(
      "Lönegränsen ... 10 × pbb / 12 ... högst lönegränsen: 90 % × månadslönen × 12 / 365; över lönegränsen: 90 % × 10 × pbb / 365 + 10 % × (månadslönen "
      + "× 12 − 10 × pbb) / 365"
    ),
  )
  almega_sick_length = SourceRef(
    "agreement",
    ALMEGA,
    at="§ 10.4.1; almega_service.txt:1106-1118",
    quote=(
      "Sjuklön betalas t o m den 90:e kalenderdagen i sjukperioden till den som varit anställd minst ett år i följd (grupp 1) ... t o m den 45:e "
      + "kalenderdagen ... till övriga (grupp 2)."
    ),
  )
  almega_karens = SourceRef(
    "agreement",
    ALMEGA,
    at="§ 10.3.2; almega_service.txt:982-1013",
    quote=(
      "För sjukfrånvaro upp till 20% av genomsnittlig veckoarbetstid (karens): månadslönen × 12 / (52 × veckoarbetstiden); överstigande 20 % till och "
      + "med dag 14: 20 % × månadslönen × 12 / (52 × veckoarbetstiden)"
    ),
  )
  almega_ceiling2025 = SourceRef("agreement", ALMEGA, at="§ 10.3.6 example; almega_service.txt:1049-1066", quote="10 × 58 800 / 12 = 49 000 kr för år 2025")
  teknik_ob = SourceRef(
    "agreement",
    TEKNIK,
    at="Förskjuten arbetstid B punkt 4, p. 61-62; teknik_tjm.txt:2686-2717",
    quote=(
      "kl. 18 till 24: månadslönen/600; från kl. 00 till 07: månadslönen/400 ... Ersättning för förskjuten arbetstid och övertidsersättning kan ej utges "
      + "samtidigt."
    ),
  )
  teknik_sick = SourceRef(
    "agreement",
    TEKNIK,
    at="§ 6 mom 4:1, p. 21-22; teknik_tjm.txt:849-891",
    quote=(
      "löneavdrag för varje timme 100 % × månadslönen × 12 / (52 × veckoarbetstiden) ... Karensavdraget ska vara 20 procent av den genomsnittliga "
      + "sjuklönen per vecka (80 % × månadslönen × 12 / 52) ... Om karensavdraget överstiger det löneavdrag ... ska sjuklönen vara 0 kronor."
    ),
  )
  teknik_sick15 = SourceRef(
    "agreement",
    TEKNIK,
    at="§ 6 mom 4:2, p. 22-23; teknik_tjm.txt:928-960",
    quote=(
      "högst 49 000 kronor: 90 % × månadslönen × 12 / 365; över: 80 % × 10 × prisbasbelopp / 365 + 10 % × månadslönen × 12 / 365 ... lönegränsen är 10 × "
      + "gällande prisbasbelopp/12"
    ),
  )
  handels_ob = SourceRef(
    "agreement",
    HANDELS,
    at="§ 8.1, p. 33; handels_da.txt:1389-1411",
    quote=(
      "måndag-fredag kl. 18.15 till 20.00: 50 %; måndag-fredag efter kl. 20.00: 70 % ... De procentuella tilläggen utges på timlönen beräknad som 1/166 "
      + "av arbetstagarens utgående fasta kontanta månadslön"
    ),
  )
  handels_highest = SourceRef(
    "agreement",
    HANDELS,
    at="§ 8.1 Anmärkning and § 9.1 Anmärkning, p. 33-34; handels_da.txt:1409-1411, 1471-1473",
    quote=(
      "Om arbetstagare har rätt till övertidsersättning ... på tid då ob-ersättning ska betalas har arbetstagaren endast rätt till den procentuellt sett "
      + "högsta ersättningen."
    ),
  )
  handels_overtime = SourceRef(
    "agreement",
    HANDELS,
    at="§ 9.2, p. 34-35; handels_da.txt:1475-1522",
    quote=(
      "För övertidsarbete som utförs till och med den 31 mars 2026: 50 procent de första två timmarna per dag ... från och med den 1 april 2026: 35 "
      + "procent de första två timmarna ... arbetstagarens personliga timlön samt kontant övertidsersättning"
    ),
  )
  grona_ob = SourceRef(
    "agreement",
    GRONA,
    at="13 § punkt 1, p. 20; grona.txt:760-772",
    quote=(
      "Måndag t.o.m. fredag från kl 20.00 till kl 06.00 påföljande dag ... Fr.o.m. 2025-04-01 26:79 kr/timme, Fr.o.m. 2026-04-01 27:59 kr/timme. Varje "
      + "påbörjad halvtimme betalas som full halvtimme."
    ),
  )
  bygg_ob = SourceRef(
    "agreement",
    BYGG,
    at="§ 2 punkt 5, p. 27; bygg.txt:972-994 (table verified in bygg.pdf)",
    quote=(
      "OB 2 = 40 % av utgående lön kl. 18.00 to 22.00 Mon-Fri ... OB-ersättning utges inte vid övertidsarbete ... (månadslönen x 12) / (52 x "
      + "genomsnittlig veckoarbetstid)"
    ),
  )
  bygg_overtime = SourceRef(
    "agreement",
    BYGG,
    at="§ 2 punkt 6.1, p. 28-29; bygg.txt:1022-1062 (table verified in bygg.pdf)",
    quote=(
      "Mon-Fri: kl. 06-17 Övertid A 30 %, 17-19 Övertid B 50 %, 19-22 Övertid C 70 %, 22-05 Övertid D 100 % ... Arbetstagare ska erhålla timersättning "
      + "för arbetade timmar samt övertidsersättning ... När övertidsersättning utges ska inte OB-ersättning utges."
    ),
  )


# Expected-side helpers


def on(day: str, iso_weekday: int) -> str:
  """Guard: a scenario date on the wrong weekday would test the wrong window."""
  if weekday(day) != iso_weekday:
    raise ValueError(f"{day} is not ISO weekday {iso_weekday}")
  return day


def rate(rule: AgreementRule, monthly: float, hourly: float | None = None) -> float:
  match rule.form:
    case "monthly_divisor":
      return round_ore_double(monthly / rule.value)
    case "kr_per_hour":
      return rule.value
    case "percent_of_hourly":
      if hourly is None:
        raise ValueError(f"{rule.id} needs a timlön")
      return round_ore_double((hourly * rule.value) / 100)


def line(rule: AgreementRule, day: str, hours: float, per_hour: float) -> PremiumLine:
  return PremiumLine(rule.id, day, hours, per_hour, round_ore_double(hours * per_hour))


def premium(lines: Sequence[PremiumLine], not_paid: Sequence[NotPaid] = ()) -> PremiumExpected:
  total = 0.0
  for li in lines:
    total += li.amount
  return PremiumExpected(lines, round_ore_double(total), not_paid)


def midsommarafton(year: int) -> str:
  """The Friday before midsommardagen, the Saturday between 20 and 26 June."""
  saturday = next(d for d in dates_between(f"{year}-06-20", f"{year}-06-26") if weekday(d) == 6)
  return add_days(saturday, -1)


def premium_scenario(
  id_: str,
  title: str,
  inputs: PremiumInputs,
  expected: PremiumExpected,
  formula: str,
  sources: Sequence[SourceRef],
  *,
  todo_reason: str | None = None,
) -> AgreementScenario:
  """A premium scenario: runnable unless it names the capability the engine lacks."""
  return Scenario(
    id=id_,
    title=title,
    area="agreement",
    status="todo" if todo_reason else "runnable",
    todo_reason=todo_reason,
    kind="premium",
    inputs=inputs,
    expected=expected,
    formula=formula,
    sources=sources,
  )


OCT = DateRange("2026-10-01", "2026-10-31")
MAR_APR = DateRange("2026-03-16", "2026-04-15")


# Scenarios


def _almega_premiums() -> list[AgreementScenario]:
  evening = AgreementRule(
    id="almega_ob_kvall_natt",
    kind="ob",
    label="Kvälls- och nattetid",
    form="monthly_divisor",
    value=480,
    when="every day 18:00-06:00",
    source=S.almega_ob,
    engine=EngineEncoding("ob_weekday_evening", (Window(EVERY_DAY, "18:00", "06:00"),)),
  )
  # Saturday 06:00 to Monday 06:00 as three windows. The day before a holiday from 18:00 has no window form (holiday-eve
  # windows are missing).
  weekend = AgreementRule(
    id="almega_ob_helg",
    kind="ob",
    label="Sön- och helgdagstid",
    form="monthly_divisor",
    value=300,
    when="Saturday 06:00 to 06:00 after the Sunday or holiday; from 18:00 the day before a holiday",
    source=S.almega_ob,
    engine=EngineEncoding("ob_weekend", (Window((6,), "06:00", "00:00"), Window((7,), "00:00", "00:00"), Window((1,), "00:00", "06:00"))),
  )
  # ob_holiday fires on every Swedish holiday the engine knows (aftnar included), from 06:00: it cannot tell a storhelg
  # from an ordinary helgdag, nor carry the night after midsommardagen to 06:00.
  storhelg = AgreementRule(
    id="almega_ob_storhelg",
    kind="ob",
    label="Storhelgstid",
    form="monthly_divisor",
    value=150,
    when="midsommarafton 06:00 to 06:00 after midsommardagen (and the other storhelger listed)",
    source=S.almega_ob,
    engine=EngineEncoding("ob_holiday", (Window(EVERY_DAY, "06:00", "00:00"),)),
  )
  ot_day = AgreementRule(
    id="almega_ot_vardag",
    kind="overtime_premium",
    label="Övertid kl 06-20 helgfria mån-fre",
    form="monthly_divisor",
    value=94,
    when="Mon-Fri 06:00-20:00, not holidays",
    source=S.almega_overtime,
  )
  ot_other = AgreementRule(
    id="almega_ot_annan_tid",
    kind="overtime_premium",
    label="Övertid annan tid",
    form="monthly_divisor",
    value=72,
    when="all other time",
    source=S.almega_overtime,
  )
  m = 36000
  tue = on("2026-10-06", 2)
  sat = on("2026-10-10", 6)
  afton = on(midsommarafton(2026), 5)
  day_hours = overlap_hours("18:00", "22:00", "06:00", "20:00")
  other_hours = overlap_hours("18:00", "22:00", "20:00", "24:00")
  return [
    premium_scenario(
      "AG-01",
      "Almega: ordinary hours 16-22 on a Tuesday, four hours at månadslön / 480",
      PremiumInputs(agreement=ALMEGA, monthly_salary=m, hours_per_week=40, period=OCT, shifts=[Shift(tue, "16:00", "22:00", "ordinary")], rules=[evening]),
      premium([line(evening, tue, overlap_hours("16:00", "22:00", "18:00", "24:00"), rate(evening, m))]),
      "Förskjuten arbetstid 18:00-22:00 = 4 h × (36 000 / 480).",
      [S.almega_ob, SRC.ob_contractual],
    ),
    premium_scenario(
      "AG-02",
      "Almega: ordinary hours 10-16 on a Saturday, six hours at månadslön / 300",
      PremiumInputs(
        agreement=ALMEGA,
        monthly_salary=m,
        hours_per_week=40,
        period=OCT,
        shifts=[Shift(sat, "10:00", "16:00", "ordinary")],
        rules=[evening, weekend],
      ),
      premium([line(weekend, sat, overlap_hours("10:00", "16:00", "06:00", "24:00"), rate(weekend, m))]),
      "Sön- och helgdagstid runs from Saturday 06:00: 6 h × (36 000 / 300). The evening window does not touch 10-16.",
      [S.almega_ob],
    ),
    premium_scenario(
      "AG-03",
      "Almega: ordinary hours 10-16 on midsommarafton 2026, six hours at månadslön / 150",
      PremiumInputs(
        agreement=ALMEGA,
        monthly_salary=m,
        hours_per_week=40,
        period=DateRange("2026-06-01", "2026-06-30"),
        shifts=[Shift(afton, "10:00", "16:00", "ordinary")],
        rules=[evening, weekend, storhelg],
      ),
      premium([line(storhelg, afton, overlap_hours("10:00", "16:00", "06:00", "24:00"), rate(storhelg, m))]),
      f"Storhelgstid from 06:00 on midsommarafton ({afton}): 6 h × (36 000 / 150); the highest band applies, not also /300 or /480. "
      + "Engine: an ob_holiday rule, which fires on every holiday it knows (midsommarafton included), so it cannot tell storhelg from helgdag.",
      [S.almega_ob],
    ),
    premium_scenario(
      "AG-04",
      "Almega: overtime 18-22 on a Tuesday pays /94 and /72, never the /480 OB on the same hours",
      PremiumInputs(
        agreement=ALMEGA,
        monthly_salary=m,
        hours_per_week=40,
        period=OCT,
        shifts=[Shift(tue, "18:00", "22:00", "overtime")],
        rules=[evening, ot_day, ot_other],
      ),
      premium(
        [line(ot_day, tue, day_hours, rate(ot_day, m)), line(ot_other, tue, other_hours, rate(ot_other, m))],
        [NotPaid(evening.id, tue, day_hours + other_hours, "Ersättning för förskjuten arbetstid och övertidsersättning kan ej utges samtidigt.")],
      ),
      "18:00-20:00 = 2 h × (36 000 / 94); 20:00-22:00 = 2 h × (36 000 / 72). The divisors include semesterlön, so the overtime "
      + "should not also be semesterlönegrundande (flag for the feature: is_vacation_basis false on these lines).",
      [S.almega_overtime, S.almega_no_overlap],
      todo_reason="needs overtime detection: Almega övertid /94 covers 06-20 on weekdays, the ordinary day, so no time window can carry it",
    ),
  ]


def _teknik_premiums() -> list[AgreementScenario]:
  m = 36000
  evening = AgreementRule(
    id="teknik_ob_18_24",
    kind="ob",
    label="kl. 18 till 24",
    form="monthly_divisor",
    value=600,
    when="working days 18:00-24:00",
    source=S.teknik_ob,
    engine=EngineEncoding("ob_weekday_evening", (Window(MON_FRI, "18:00", "00:00"),)),
  )
  night = AgreementRule(
    id="teknik_ob_00_07",
    kind="ob",
    label="kl. 00 till 07",
    form="monthly_divisor",
    value=400,
    when="00:00-07:00",
    source=S.teknik_ob,
    engine=EngineEncoding("ob_night", (Window(MON_FRI, "00:00", "07:00"),)),
  )
  wed = on("2026-10-07", 3)
  thu = add_days(wed, 1)
  return [
    premium_scenario(
      "AG-05",
      "Teknik: a shift Wednesday 20:00 to Thursday 02:00 splits at midnight into /600 and /400",
      PremiumInputs(
        agreement=TEKNIK, monthly_salary=m, hours_per_week=40, period=OCT, shifts=[Shift(wed, "20:00", "02:00", "ordinary")], rules=[evening, night]
      ),
      premium(
        [
          line(evening, wed, overlap_hours("20:00", "24:00", "18:00", "24:00"), rate(evening, m)),
          line(night, thu, overlap_hours("00:00", "02:00", "00:00", "07:00"), rate(night, m)),
        ]
      ),
      "20:00-24:00 = 4 h × (36 000 / 600) on Wednesday; 00:00-02:00 = 2 h × (36 000 / 400) on Thursday.",
      [S.teknik_ob, SRC.ob_contractual],
    )
  ]


def _handels_premiums() -> list[AgreementScenario]:
  basis = "månadslön / 166"
  ob50 = AgreementRule(
    id="handels_ob_50",
    kind="ob",
    label="mån-fre 18.15 to 20.00",
    form="percent_of_hourly",
    value=50,
    hourly_basis=basis,
    when="Mon-Fri 18:15-20:00",
    source=S.handels_ob,
    engine=EngineEncoding("ob_weekday_evening", (Window(MON_FRI, "18:15", "20:00"),), hourly_divisor=166),
  )
  ob70 = AgreementRule(
    id="handels_ob_70",
    kind="ob",
    label="mån-fre efter 20.00",
    form="percent_of_hourly",
    value=70,
    hourly_basis=basis,
    when="Mon-Fri after 20:00",
    source=S.handels_ob,
    engine=EngineEncoding("ob_weekday_evening", (Window(MON_FRI, "20:00", "00:00"),), hourly_divisor=166),
  )
  ot_pay = AgreementRule(
    id="handels_ot_timlon",
    kind="overtime_hourly_pay",
    label="personlig timlön för övertidstimmen",
    form="percent_of_hourly",
    value=100,
    hourly_basis=basis,
    when="every overtime hour",
    source=S.handels_overtime,
  )
  # "The first two overtime hours per day" is a count, not a clock window: the engine encoding stands in with the window
  # the scenario's overtime falls in (06-08 and 17-19 on weekdays).
  ot50 = AgreementRule(
    id="handels_ot_50",
    kind="overtime_premium",
    label="de första två timmarna",
    form="percent_of_hourly",
    value=50,
    hourly_basis=basis,
    when="first two overtime hours per day, before and after ordinary hours together",
    valid_to="2026-03-31",
    source=S.handels_overtime,
    engine=EngineEncoding("overtime_50", (Window(MON_FRI, "06:00", "08:00"), Window(MON_FRI, "17:00", "19:00")), hourly_divisor=166),
  )
  ot35 = replace(ot50, id="handels_ot_35", value=35, valid_from="2026-04-01", valid_to=None)

  m = 30000
  t = round_ore_double(m / 166)
  oct_tue = on("2026-10-06", 2)
  mon = on("2026-03-30", 1)
  wed = on("2026-04-08", 3)
  tue = on("2026-04-07", 2)
  thu = on("2026-04-09", 4)
  two_hours = overlap_hours("06:00", "08:00", "06:00", "08:00")
  before = overlap_hours("17:00", "19:00", "17:00", "18:15")
  in_ob = overlap_hours("17:00", "19:00", "18:15", "20:00")
  return [
    premium_scenario(
      "AG-06",
      "Handels: ordinary hours 17-21 on a Tuesday, 18.15-20 at 50 % and 20-21 at 70 % of månadslön / 166",
      PremiumInputs(
        agreement=HANDELS,
        monthly_salary=m,
        hours_per_week=38.25,
        period=OCT,
        shifts=[Shift(oct_tue, "17:00", "21:00", "ordinary")],
        rules=[ob50, ob70],
      ),
      premium(
        [
          line(ob50, oct_tue, overlap_hours("17:00", "21:00", "18:15", "20:00"), rate(ob50, m, t)),
          line(ob70, oct_tue, overlap_hours("17:00", "21:00", "20:00", "24:00"), rate(ob70, m, t)),
        ]
      ),
      "Timlön = 30 000 / 166. 1,75 h × 50 % of it plus 1 h × 70 % of it.",
      [S.handels_ob, SRC.ob_contractual],
    ),
    premium_scenario(
      "AG-07",
      "Handels: the first-two-hours overtime premium steps from 50 % to 35 % on 1 April 2026 inside one pay period",
      PremiumInputs(
        agreement=HANDELS,
        monthly_salary=m,
        hours_per_week=38.25,
        period=MAR_APR,
        shifts=[Shift(mon, "06:00", "08:00", "overtime"), Shift(wed, "06:00", "08:00", "overtime")],
        rules=[ot_pay, ot50, ot35],
      ),
      premium(
        [
          line(ot_pay, mon, two_hours, rate(ot_pay, m, t)),
          line(ot50, mon, two_hours, rate(ot50, m, t)),
          line(ot_pay, wed, two_hours, rate(ot_pay, m, t)),
          line(ot35, wed, two_hours, rate(ot35, m, t)),
        ]
      ),
      "Each overtime hour pays the personlig timlön (30 000 / 166) plus the premium valid on the day the work is done: "
      + "50 % on 30 March (to 31 March 2026), 35 % on 8 April (from 1 April 2026). Morning overtime avoids every OB window. "
      + "Engine: the premium rules split by validity date; the timlön line is pay for the hour, not compared.",
      [S.handels_overtime],
    ),
    premium_scenario(
      "AG-08",
      "Handels: overtime 17-19 on a Thursday; on 18.15-19 only the higher of overtime 35 % and OB 50 % is paid",
      PremiumInputs(
        agreement=HANDELS,
        monthly_salary=m,
        hours_per_week=38.25,
        period=MAR_APR,
        shifts=[Shift(thu, "17:00", "19:00", "overtime")],
        rules=[ot_pay, ot35, ob50],
      ),
      premium(
        [
          line(ot_pay, thu, before + in_ob, rate(ot_pay, m, t)),
          line(ot35, thu, before, rate(ot35, m, t)),
          # The 50 % OB rate is the higher one on 18.15-19.00; it is paid instead of, not on top of, the 35 %.
          line(ob50, thu, in_ob, rate(ob50, m, t)),
        ],
        [NotPaid(ot35.id, thu, in_ob, "endast rätt till den procentuellt sett högsta ersättningen: 50 % replaces 35 % on 18.15-19.00, they are not added")],
      ),
      "2 h timlön; 17:00-18:15 premium 35 %; 18:15-19:00 falls in the 50 % OB window, so the premium is max(35 %, 50 %) = 50 %, never 85 %. "
      + "Reading: the Anmärkning applies to overtime worked on OB time; confirm with the agreement parties if a customer disputes it. "
      + "Engine: equal priority, so the higher rate per hour (OB 50 %) wins 18:15-19:00; the timlön line is not compared.",
      [S.handels_highest, S.handels_overtime, S.handels_ob],
    ),
    # One Handels rule set for ordinary and overtime hours.
    premium_scenario(
      "AG-16",
      "Handels: one rule set prices Tuesday's ordinary 17-21 as OB only and Thursday's overtime 17-19 as overtime premium plus OB",
      PremiumInputs(
        agreement=HANDELS,
        monthly_salary=m,
        hours_per_week=38.25,
        period=MAR_APR,
        shifts=[Shift(tue, "17:00", "21:00", "ordinary"), Shift(thu, "17:00", "19:00", "overtime")],
        rules=[ob50, ob70, ot35],
      ),
      premium(
        [
          line(ob50, tue, overlap_hours("17:00", "21:00", "18:15", "20:00"), rate(ob50, m, t)),
          line(ob70, tue, overlap_hours("17:00", "21:00", "20:00", "24:00"), rate(ob70, m, t)),
          line(ot35, thu, before, rate(ot35, m, t)),
          line(ob50, thu, in_ob, rate(ob50, m, t)),
        ],
        [NotPaid(ot35.id, tue, overlap_hours("17:00", "21:00", "17:00", "18:15"), "ordinary hours carry no övertid premium")],
      ),
      "AG-06 and AG-08 in one company and one period: the same clock time is OB-only when ordinary and premium-bearing when overtime.",
      [S.handels_ob, S.handels_overtime, S.handels_highest],
      todo_reason="needs overtime detection: the engine sees worked minutes, not ordinary versus overtime, so 35 % on 17-19 also hits ordinary hours",
    ),
  ]


def _grona_premiums() -> list[AgreementScenario]:
  # Only the weekday window is encoded: the scenarios work Monday to Friday.
  ob2025 = AgreementRule(
    id="grona_ob_2025",
    kind="ob",
    label="Ordinarie OB",
    form="kr_per_hour",
    value=26.79,
    when="Mon-Fri 20:00-06:00, Sat and aftnar from 16:00, Sun and holidays 06:00-06:00",
    valid_from="2025-04-01",
    valid_to="2026-03-31",
    time_rounding="started_half_hour",
    source=S.grona_ob,
    engine=EngineEncoding("ob_night", (Window(MON_FRI, "20:00", "06:00"),)),
  )
  ob2026 = replace(ob2025, id="grona_ob_2026", value=27.59, valid_from="2026-04-01", valid_to=None)
  mon = on("2026-03-30", 1)
  wed = on("2026-04-08", 3)
  march_hours = ceil_half_hours(overlap_hours("18:00", "23:00", "20:00", "24:00"))
  april_hours = ceil_half_hours(overlap_hours("19:00", "22:20", "20:00", "24:00"))
  april_whole = overlap_hours("19:00", "22:00", "20:00", "24:00")
  march_shift = Shift(mon, "18:00", "23:00", "ordinary")
  whole_shift = Shift(wed, "19:00", "22:00", "ordinary")

  def inputs(april_shift: Shift, rules: Sequence[AgreementRule]) -> PremiumInputs:
    return PremiumInputs(agreement=GRONA, monthly_salary=27000, hours_per_week=40, period=MAR_APR, shifts=[march_shift, april_shift], rules=rules)

  return [
    premium_scenario(
      "AG-09",
      "Gröna Riks: OB 26,79 kr/h until 31 March, 27,59 kr/h from 1 April 2026, started half hours paid in full",
      inputs(Shift(wed, "19:00", "22:20", "ordinary"), [ob2025, ob2026]),
      premium([line(ob2025, mon, march_hours, ob2025.value), line(ob2026, wed, april_hours, ob2026.value)]),
      "30 March: 20:00-23:00 = 3 h × 26,79. 8 April: 20:00-22:20 = 2 h 20 min, a started half hour counts in full, so 2,5 h × 27,59. "
      + "The rate follows the date the hours are worked, not the payment date.",
      [S.grona_ob, SRC.ob_contractual],
      todo_reason="no time rounding on premium rules: a started half hour (22:00-22:20) is not paid as a full half hour",
    ),
    # The rate step alone, on whole hours (AG-09 keeps the half-hour rounding).
    premium_scenario(
      "AG-15",
      "Gröna Riks: OB 26,79 kr/h on 30 March and 27,59 kr/h on 8 April 2026, one pay period, whole hours",
      inputs(whole_shift, [ob2025, ob2026]),
      premium([line(ob2025, mon, march_hours, ob2025.value), line(ob2026, wed, april_whole, ob2026.value)]),
      "30 March: 20:00-23:00 = 3 h × 26,79. 8 April: 20:00-22:00 = 2 h × 27,59. The rate follows the date the hours are worked.",
      [S.grona_ob, SRC.ob_contractual],
    ),
    # PROCESS.md P5: the agreement ran out and no successor was entered.
    premium_scenario(
      "AG-17",
      "Gröna Riks: an OB rule valid to 31 March 2026 with no successor pays 30 March and nothing on 8 April",
      inputs(whole_shift, [ob2025]),
      premium(
        [line(ob2025, mon, march_hours, ob2025.value)],
        [NotPaid(ob2025.id, wed, april_whole, "the rule ended 31 March; the old rate is not carried forward")],
      ),
      "30 March: 3 h × 26,79 under the rule; 8 April falls after valid_to, so the expired rule pays nothing (no silent carry-forward).",
      [S.grona_ob],
    ),
  ]


def _bygg_premiums() -> list[AgreementScenario]:
  m = 36000
  hourly = round_ore_double((m * 12) / (52 * 40))
  # Timlön = månadslön × 12 / (52 × 40) = månadslön / 173,33 (2080 / 12 at the two decimals hourly_divisor holds). "No OB
  # on overtime" is the övertid rules at a higher priority than OB 2 on the same window.
  divisor = round_ore_double((52 * 40) / 12)
  basis = "månadslön × 12 / (52 × veckoarbetstid)"
  pay = AgreementRule(
    id="bygg_timersattning",
    kind="overtime_hourly_pay",
    label="timersättning för arbetade timmar",
    form="percent_of_hourly",
    value=100,
    hourly_basis=basis,
    when="every overtime hour",
    source=S.bygg_overtime,
  )
  ot_b = AgreementRule(
    id="bygg_ot_b",
    kind="overtime_premium",
    label="Övertid B",
    form="percent_of_hourly",
    value=50,
    hourly_basis=basis,
    when="Mon-Fri 17:00-19:00 and 05:00-06:00",
    source=S.bygg_overtime,
    engine=EngineEncoding("overtime_50", (Window(MON_FRI, "17:00", "19:00"), Window(MON_FRI, "05:00", "06:00")), priority=10, hourly_divisor=divisor),
  )
  ot_c = AgreementRule(
    id="bygg_ot_c",
    kind="overtime_premium",
    label="Övertid C",
    form="percent_of_hourly",
    value=70,
    hourly_basis=basis,
    when="Mon-Fri 19:00-22:00",
    source=S.bygg_overtime,
    engine=EngineEncoding("overtime_50", (Window(MON_FRI, "19:00", "22:00"),), priority=10, hourly_divisor=divisor),
  )
  ob2 = AgreementRule(
    id="bygg_ob_2",
    kind="ob",
    label="OB 2",
    form="percent_of_hourly",
    value=40,
    hourly_basis=basis,
    when="Mon-Fri 18:00-22:00",
    source=S.bygg_ob,
    engine=EngineEncoding("ob_weekday_evening", (Window(MON_FRI, "18:00", "22:00"),), hourly_divisor=divisor),
  )
  tue = on("2026-10-06", 2)
  hours_b = overlap_hours("17:00", "21:00", "17:00", "19:00")
  hours_c = overlap_hours("17:00", "21:00", "19:00", "22:00")
  return [
    premium_scenario(
      "AG-10",
      "Bygg: overtime 17-21 on a Tuesday pays Övertid B and C; no OB 2 on the overtime hours",
      PremiumInputs(
        agreement=BYGG,
        monthly_salary=m,
        hours_per_week=40,
        period=OCT,
        shifts=[Shift(tue, "17:00", "21:00", "overtime")],
        rules=[pay, ot_b, ot_c, ob2],
      ),
      premium(
        [
          line(pay, tue, hours_b + hours_c, rate(pay, m, hourly)),
          line(ot_b, tue, hours_b, rate(ot_b, m, hourly)),
          line(ot_c, tue, hours_c, rate(ot_c, m, hourly)),
        ],
        [NotPaid(ob2.id, tue, overlap_hours("17:00", "21:00", "18:00", "22:00"), "OB-ersättning utges inte vid övertidsarbete.")],
      ),
      "Timlön = 36 000 × 12 / (52 × 40). 4 h timersättning; 17-19 = 2 h × 50 %; 19-21 = 2 h × 70 %. OB 2 (40 %, 18-22) is not paid on overtime. "
      + "Engine: övertid B and C outrank OB 2 by priority on every weekday minute 17-22; the timersättning line is not compared.",
      [S.bygg_overtime, S.bygg_ob],
    )
  ]


def _sick_pay_from_day_15() -> list[AgreementScenario]:
  pbb = 59200
  ceiling = round_ore_double((10 * pbb) / 12)

  def almega_deduction(m: float) -> float:
    if m <= ceiling:
      return round_ore_double((0.9 * m * 12) / 365)
    return round_ore_double((0.9 * 10 * pbb) / 365 + (0.1 * (m * 12 - 10 * pbb)) / 365)

  def teknik_deduction(m: float) -> float:
    if m <= ceiling:
      return round_ore_double((0.9 * m * 12) / 365)
    return round_ore_double((0.8 * 10 * pbb) / 365 + (0.1 * m * 12) / 365)

  first = "2026-09-21"
  first_day = add_days(first, 14)
  last_day = "2026-10-16"
  days = calendar_days(first_day, last_day)
  out: list[AgreementScenario] = []
  for id_, m in (("AG-11", 36000), ("AG-12", 60000)):
    deduction_per_day = almega_deduction(m)
    full_calendar_day = round_ore_double((m * 12) / 365)
    top_up_per_day = round_ore_double(full_calendar_day - deduction_per_day)
    out.append(
      Scenario(
        id=id_,
        title=f"Almega sick day 15-90 at {m} kr ({'below' if m <= ceiling else 'above'} the 10 pbb / 12 ceiling): the employer tops up Försäkringskassan",
        area="agreement",
        status="todo",
        todo_reason="no agreement sjuklön from day 15: the engine deducts sick day 15+ in full and pays no top-up to day 90",
        kind="sick-topup",
        inputs=SickTopUpInputs(
          agreement=ALMEGA,
          monthly_salary=m,
          prisbasbelopp=pbb,
          first_sick_day=first,
          first_day=first_day,
          last_day=last_day,
          employed_at_least_one_year=True,
        ),
        expected=SickTopUpExpected(
          ceiling_monthly=ceiling,
          deduction_per_day=deduction_per_day,
          full_calendar_day=full_calendar_day,
          top_up_per_day=top_up_per_day,
          days=days,
          total_deduction=round_ore_double(days * deduction_per_day),
          total_top_up=round_ore_double(days * top_up_per_day),
          last_sick_pay_day=90,
        ),
        formula="Up to the ceiling (10 × 59 200 / 12): sjukavdrag per calendar day = 90 % × månadslön × 12 / 365, so 10 % of the day stays paid."
        if m <= ceiling
        else "Above the ceiling: sjukavdrag per calendar day = 90 % × 10 × pbb / 365 + 10 % × (månadslön × 12 − 10 × pbb) / 365; "
        + "never more than månadslön × 12 / 365 (10.3.7).",
        sources=[S.almega_sick15, S.almega_sick_length, SRC.pbb2026, S.teknik_sick15],
        anchors=[
          Anchor("Almega 2025 example: ceiling 10 × 58 800 / 12 = 49 000 kr", round_ore_double((10 * 58800) / 12), 49000, 0),
          Anchor("Teknik mom 4:2 gives the same deduction per day (equivalent formulas)", deduction_per_day, teknik_deduction(m), 0.01),
        ],
      )
    )
  return out


def _karens_comparisons() -> list[AgreementScenario]:
  """Teknik in money against Almega in hours."""
  m = 36000
  w = 40
  t = (m * 12) / (52 * w)

  def teknik(h: float) -> float:
    return round_ore_double(h * t - 0.8 * h * t + min(0.2 * 0.8 * ((m * 12) / 52), 0.8 * h * t))

  def almega(h: float) -> float:
    return round_ore_double(min(h, 0.2 * w) * t + max(0, h - 0.2 * w) * 0.2 * t)

  employee = EmployeeSpec(
    salary_type="monthly", monthly_salary=m, personnummer="198811020000", tax_table=33, vacation_rule="procentregeln", employment_start="2019-03-01"
  )

  def inputs(absence: AbsenceInputs, sick_hours: float) -> KarensCompareInputs:
    payslip = PayslipInputs(
      employee=employee, period=PayPeriod("2026-10-01", "2026-10-31", "2026-10-23"), policy={"sick_rate": "annual_hourly"}, absence=absence
    )
    return KarensCompareInputs(payslip=payslip, monthly_salary=m, hours_per_week=w, sick_hours=sick_hours)

  return [
    Scenario(
      id="AG-13",
      title="Karens three full days: Teknik (20 % of a week's sjuklön in money) equals Almega (first 20 % of the week in hours), and the engine matches",
      area="agreement",
      status="runnable",
      kind="karens-compare",
      inputs=inputs(AbsenceInputs(period_days=[sick_day(d) for d in ("2026-10-06", "2026-10-07", "2026-10-08")]), 24),
      expected=KarensCompareExpected(teknik(24), almega(24), 0.1),
      formula="T = månadslön × 12 / (52 × 40). Teknik: 24 h × T − 24 h × 80 % × T + min(20 % × 80 % × månadslön × 12 / 52, sjuklön). "
      + "Almega: 8 h × T + 16 h × 20 % × T. Both are 11,2 × T; the engine (sick_rate = annual_hourly) rounds T to öre first.",
      sources=[S.teknik_sick, S.almega_karens, SRC.conv_sick_annual_hourly],
    ),
    Scenario(
      id="AG-14",
      title="Karens for a half day (4 h): the karensavdrag is capped at the sjuklön, so the day costs 4 h of pay under both agreements",
      area="agreement",
      status="runnable",
      kind="karens-compare",
      inputs=inputs(AbsenceInputs(period_days=[sick_day("2026-10-06", 4)]), 4),
      expected=KarensCompareExpected(teknik(4), almega(4), 0.1),
      formula='Teknik: 4 h × T less 4 h × 80 % × T plus a karensavdrag capped at that sjuklön ("sjuklönen ska vara 0 kronor"); '
      + "Almega: 4 h within the first 20 % at full T.",
      sources=[S.teknik_sick, S.almega_karens, SRC.sick_karens],
    ),
  ]


AGREEMENT_SCENARIOS: list[AgreementScenario] = [
  *_almega_premiums(),
  *_teknik_premiums(),
  *_handels_premiums(),
  *_grona_premiums(),
  *_bygg_premiums(),
  *_sick_pay_from_day_15(),
  *_karens_comparisons(),
]
