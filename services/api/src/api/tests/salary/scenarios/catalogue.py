"""Payroll scenario catalogue: shared types and the source registry (port of Accounted's
src/lib/salary/__tests__/scenarios/catalogue.ts).

Every scenario names its inputs, the figures the law, the agreement or the documented company convention says it must
produce, the formula in words and where the formula comes from. Expected figures are computed in code from the cited
formula (formulas.py), never by calling the engine helper under test and never typed in from mental arithmetic.

Status:
- runnable: runs against the engine today and must pass.
- engine-bug: runs today and is expected to fail (a strict xfail); the note says what the engine does instead and why
  the scenario believes the source. Fixing the engine turns the strict xfail red, the signal to flip the status to
  runnable.
- todo: the engine lacks a capability the scenario needs, so the area tests skip it and only test_catalogue.py checks
  its data; the expected data is complete, and todo_reason names the missing capability in one line, so the feature
  that adds it can turn it runnable.

Source extracts: agreement and statute citations give the document, the section and the printed page, plus the line in
the plain-text extract the catalogue was verified against (e.g. handels_da.txt:1395), so a reviewer can find the exact
sentence.
"""

import os
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

import pytest

type ScenarioArea = Literal["law-baseline", "vacation-liability", "agreement"]
type ScenarioStatus = Literal["runnable", "engine-bug", "todo"]
type SourceKind = Literal["statute", "skill", "agreement", "standard", "url", "convention"]


@dataclass(frozen=True, slots=True)
class SourceRef:
  """ref: the document or file. at: lines, section or page inside it. quote: the load-bearing words, verbatim."""

  kind: SourceKind
  ref: str
  at: str | None = None
  quote: str | None = None


@dataclass(frozen=True, slots=True)
class Anchor:
  """A published worked example the cited formula must reproduce: |computed - published| <= tolerance pins the formula
  (not the engine) to the source."""

  label: str
  computed: float
  published: float
  tolerance: float


@dataclass(frozen=True, slots=True, kw_only=True)
class Scenario[Inputs, Expected]:
  """kind names the runner that executes the scenario. formula is in words, including the rounding convention. note is
  required for engine-bug (what the engine does instead), todo_reason for todo (the capability the engine lacks)."""

  id: str
  title: str
  area: ScenarioArea
  status: ScenarioStatus
  kind: str
  inputs: Inputs
  expected: Expected
  formula: str
  sources: Sequence[SourceRef]
  note: str | None = None
  todo_reason: str | None = None
  anchors: Sequence[Anchor] = ()


# Source registry: one place per citation, reused by the data files.

_SKILL = ".claude/skills/swedish-payroll/references"


def _accounted(module: str) -> str:
  """A convention is quoted from the Accounted module that documents it, `at` giving that file's lines at f55bc8614;
  its port is the api.salary module of the same name."""
  return f"Accounted src/lib/salary/{module}.ts"


class SRC:
  # Semesterlagen (1977:480), text extract sem.txt (riksdagen.se).
  seml3 = SourceRef(
    "statute",
    "Semesterlagen (1977:480) 3 §",
    at="sem.txt:57-60",
    quote="Med semesterår avses tiden från och med den 1 april ett år till och med den 31 mars påföljande år.",
  )
  seml7 = SourceRef(
    "statute",
    "Semesterlagen (1977:480) 7 §",
    at="sem.txt:107-117",
    quote="Kvoten multipliceras med tjugofem. Om ett brutet tal då uppstår, avrundas detta till närmast högre hela tal.",
  )
  seml12a = SourceRef("statute", "Semesterlagen (1977:480) 12 a §", at="sem.txt:203")
  seml16 = SourceRef("statute", "Semesterlagen (1977:480) 16 §", at="sem.txt:264-290")
  seml16a = SourceRef(
    "statute",
    "Semesterlagen (1977:480) 16 a § andra stycket",
    at="sem.txt:298-300",
    quote="Semestertillägget för varje betald semesterdag är ... för månadsavlönade arbetstagare 0,43 procent av månadslönen.",
  )
  seml16a1 = SourceRef(
    "statute", "Semesterlagen (1977:480) 16 a § första stycket", at="sem.txt:294-296", quote="den vid semestertillfället aktuella vecko- eller månadslönen"
  )
  seml16b = SourceRef(
    "statute",
    "Semesterlagen (1977:480) 16 b § första stycket",
    at="sem.txt:311-313",
    quote="Semesterlön enligt procentregeln utgör tolv procent av arbetstagarens förfallna lön i en anställning under intjänandeåret.",
  )
  seml16b2 = SourceRef(
    "statute",
    "Semesterlagen (1977:480) 16 b § andra stycket 1-2",
    at="sem.txt:315-320",
    quote="I lönesumman ska inte följande inräknas: 1. semesterlön, 2. ersättning för dag då arbetstagaren ... haft semesterlönegrundande frånvaro",
  )
  seml16b3 = SourceRef(
    "statute",
    "Semesterlagen (1977:480) 16 b § tredje stycket",
    at="sem.txt:326-331",
    quote="ökas i stället lönesumman med ett belopp motsvarande den inkomst arbetstagaren skulle ha haft",
  )
  seml17 = SourceRef(
    "statute",
    "Semesterlagen (1977:480) 17 §",
    at="sem.txt:338-342",
    quote="semesterlönegrundande när det gäller ledighet på grund av sjukdom, om frånvaron under intjänandeåret inte överstiger 180 dagar",
  )
  seml17a1 = SourceRef(
    "statute", "Semesterlagen (1977:480) 17 a § första stycket 1", at="sem.txt:353-355", quote="om frånvaron under intjänandeåret inte överstiger 120 dagar"
  )
  seml17a3 = SourceRef(
    "statute",
    "Semesterlagen (1977:480) 17 a § första stycket 3",
    at="sem.txt:360-364",
    quote="om frånvaron för varje barn ... sammanlagt inte överstiger 120 dagar",
  )
  seml18 = SourceRef(
    "statute",
    "Semesterlagen (1977:480) 18 §",
    at="sem.txt:406-416",
    quote="mer än tjugo semesterdagar med lön, får spara en eller flera sådana överskjutande dagar",
  )
  seml22 = SourceRef(
    "statute",
    "Semesterlagen (1977:480) 22 §",
    at="sem.txt:452-455",
    quote="Samtliga sparade semesterdagar som läggs ut ska betraktas som intjänade under det närmast föregående intjänandeåret.",
  )
  seml28 = SourceRef(
    "statute",
    "Semesterlagen (1977:480) 28 §",
    at="sem.txt:496-499",
    quote="Om anställningen upphör innan arbetstagaren har fått den semesterlön som tjänats in, ska arbetstagaren i stället få semesterersättning.",
  )
  seml29 = SourceRef(
    "statute", "Semesterlagen (1977:480) 29 §", at="sem.txt:517-518", quote="Semesterersättning bestäms enligt grunderna för beräkning av semesterlön."
  )

  # swedish-payroll skill references.
  sick_karens = SourceRef(
    "skill",
    f"{_SKILL}/sick-pay.md",
    at="7-17",
    quote="karensavdrag = weekly_sjuklön × 0.20; For a 30,000 SEK/month employee at 40 hrs/week: karensavdrag ≈ 1,108 SEK.",
  )
  sick_one_per_period = SourceRef(
    "skill",
    f"{_SKILL}/sick-pay.md",
    at="19",
    quote="Only one karensavdrag per sjuklöneperiod. The allmänt högriskskydd limits karensavdrag to maximum 10 per rolling 12-month period.",
  )
  sick_day2to14 = SourceRef(
    "skill",
    f"{_SKILL}/sick-pay.md",
    at="21-23",
    quote="Sjuklön = 80% of the salary and anställningsförmåner the employee loses due to sickness, calculated per scheduled work hour.",
  )
  sick_lakarintyg = SourceRef("skill", f"{_SKILL}/sick-pay.md", at="27", quote="Required from day 8 (SjLL 8 §).")
  sick_aterinsjuknande = SourceRef(
    "skill",
    f"{_SKILL}/sick-pay.md",
    at="29-31",
    quote=(
      "If the employee falls sick again within 5 calendar days, the same sjuklöneperiod continues (no new karensavdrag). The remaining days of the "
      + "original 14-day period are used."
    ),
  )
  sick_day15 = SourceRef(
    "skill",
    f"{_SKILL}/sick-pay.md",
    at="33-35",
    quote="Day 15+: Försäkringskassan. The employer must report to Försäkringskassan within 7 calendar days after the sjuklöneperiod ends.",
  )
  avgifter_total = SourceRef(
    "skill", f"{_SKILL}/social-charges.md", at="5-16", quote="Total: 31.42% (unchanged since 2009). Calculated on full gross with no cap."
  )
  avgifter_reduced = SourceRef(
    "skill",
    f"{_SKILL}/social-charges.md",
    at="23",
    quote="The reduced rate (only ålderspensionsavgift 10.21%) applies if the person reached the riktålder at year's start. ... For 2026: born 1938-1958",
  )
  avgifter_youth = SourceRef(
    "skill",
    f"{_SKILL}/social-charges.md",
    at="25",
    quote="20.81% in total, on salary up to 25,000 SEK/month ... the part above 25,000 SEK/month is charged at 31.42% ... born 2003-2007 for tax year 2026",
  )
  pbb2026 = SourceRef("skill", f"{_SKILL}/social-charges.md", at="45", quote="Prisbasbelopp (PBB) | 58,800 | 59,200")
  vac_procent = SourceRef(
    "skill", f"{_SKILL}/vacation-pay.md", at="9-11", quote="Semesterlön = 12% of total semesterlönegrundande income during the intjänandeår."
  )
  vac_sammalon = SourceRef(
    "skill", f"{_SKILL}/vacation-pay.md", at="5-7", quote="semestertillägg of minimum 0.43% of monthly salary per vacation day (many CBAs use 0.8%)"
  )
  vac_accrual = SourceRef(
    "skill",
    f"{_SKILL}/vacation-pay.md",
    at="27-29",
    quote="Debit 7519 and credit 2940 for social charges on the accrual (31.42% for standard employees, 10.21% for 67+).",
  )
  vac_saved = SourceRef(
    "skill",
    f"{_SKILL}/vacation-pay.md",
    at="39-43",
    quote=(
      "Saved days are valued using the most recent intjänandeår's calculation. Upon termination, all untaken days must be paid as semesterersättning "
      + "within 1 month."
    ),
  )
  vac_short_week = SourceRef(
    "skill",
    f"{_SKILL}/vacation-pay.md",
    at="56-57",
    quote=(
      "Days off = paid days x workdays per week / 5, rounded up ... Pay and pools stay on the paid days: the semestertillägg is \"för varje betald "
      + "semesterdag\""
    ),
  )
  vac_qualifying_absence = SourceRef(
    "skill", f"{_SKILL}/vacation-pay.md", at="45-47", quote="sjukfrånvaro (first 180 days), föräldraledighet (up to 120 days per child ...)"
  )
  kostforman2026 = SourceRef(
    "skill",
    f"{_SKILL}/benefits.md",
    at="44-54",
    quote="2026 | 310 SEK | 124 SEK | 62 SEK ... If the employee pays ≥ schablonvärde via nettolöneavdrag, no taxable benefit arises.",
  )
  tax_table_lookup = SourceRef("skill", f"{_SKILL}/tax-tables.md", at="22-28", quote="Look up the monthly gross salary bracket to find the withholding amount")
  tax_columns = SourceRef("skill", f"{_SKILL}/tax-tables.md", at="11-20")
  processing_order = SourceRef(
    "skill",
    ".claude/skills/swedish-payroll/SKILL.md",
    at="Processing order for gross-to-net",
    quote="bruttolöneavdrag → förmånsvärden (reduced by nettolöneavdrag) → tax base → skattetabell lookup → net pay",
  )
  ob_contractual = SourceRef(
    "skill",
    f"{_SKILL}/ob-overtime.md",
    at="3-5",
    quote="No Swedish law sets OB rates. ... payroll software must treat every rate, window, and divisor as configuration",
  )
  agi_correction = SourceRef(
    "skill",
    f"{_SKILL}/agi-filing.md",
    at="53-55",
    quote="Corrections require resubmitting a complete AGI for the same period with the same specifikationsnummer.",
  )

  # Other statutes and standards.
  sff22 = SourceRef("statute", "Skatteförfarandeförordningen (2011:1261) 22 kap. 1 §", quote="öretal bortfaller (skatteavdrag i hela kronor)")
  sfl11 = SourceRef("statute", "Skatteförfarandelagen (2011:1244) 11 kap. 16-17 §§ (engångsbelopp)")
  skv434 = SourceRef("standard", "Skatteverket SKV 434, allmänna tabeller månad 2026 (bundled as api.salary.tax_tables_fallback)")
  agi_truncation = SourceRef(
    "standard",
    "Skatteverket Teknisk beskrivning AGI 1.1.18, kontroll B_006 (avgift per sats on whole-krona underlag)",
    at="cited in Accounted src/lib/salary/declared-avgifter.ts:6-16",
  )
  k2_1710 = SourceRef(
    "standard",
    "BFNAR 2016:10 (K2) punkt 17.10",
    at="k2.txt:14750-14759",
    quote="Lagstadgade arbetsgivaravgifter ska ingå i semesterlöneskulden. ... Semesterlöneskulden ska beräknas individuellt för varje anställd.",
  )
  k2_17b = SourceRef(
    "standard",
    "BFNAR 2016:10 (K2) exempel 17 b",
    at="k2.txt:21423-21449",
    quote=(
      "Semesterlönen per semesterdag beräknas till 5,4 % av månadslönen. Den består dels av lön (4,6 %), dels av semesterlönetillägg (0,8 %). "
      + "Semesterlöneskulden blir 162 000 kr (30 000 × 0,054 × 100 dagar)."
    ),
  )
  fortnox_procent = SourceRef(
    "url",
    "https://www.fortnox.se/fortnox-foretagsguide/lon-och-loneadministration/sa-mycket-kostar-en-anstalld",
    at="fetched 2026-10-27",
    quote="(100 000 * 12%) / 25 = 480 kronor; (100 000 * 14,4%) / 30 = 480 kronor; (30 000 0,43%) 25 = 3225 kronor",
  )
  spiris_sammalon = SourceRef(
    "url",
    "https://www.spiris.se/support/lon/semesterarsavslut",
    at="fetched 2026-10-27",
    quote="Ersättningen beräknas Månadslön * (4,6 % + Semestertillägg %) = Semesterdaglön",
  )

  # Company calculation conventions (documented choices, not law).
  conv_daily_divisor = SourceRef(
    "convention", _accounted("work-schedule"), at="26-27", quote="LEGACY_DAILY_DIVISOR = 21 (52 weeks x 5 workdays / 12 months, rounded down)"
  )
  conv_policy = SourceRef(
    "convention", _accounted("calculation-policy"), at="27-103", quote="partial_month, sick_rate, long_leave, leave_context, net_rounding, one_off_tax_rounding"
  )
  conv_partial_workdays = SourceRef(
    "convention",
    _accounted("calculation-policy"),
    at="31-35",
    quote="workdays: månadslön × arbetsdagar i anställning / arbetsdagar i perioden (Mon-Fri, no holiday exclusion)",
  )
  conv_partial_calendar = SourceRef(
    "convention",
    _accounted("calculation-policy"),
    at="36-40",
    quote="annual_calendar_days: (månadslön × 12 / 365) rounded to öre, times the calendar days employed inside the period",
  )
  conv_sick_annual_hourly = SourceRef(
    "convention",
    _accounted("calculation-policy"),
    at="42-53",
    quote="Timlön = månadslön × 12 / (52 × veckoarbetstid); sjukavdrag per timme = timlön; sjuklön per timme = 80 % × timlön",
  )
  conv_long_leave_calendar = SourceRef(
    "convention",
    _accounted("calculation-policy"),
    at="54-67",
    quote="A longer episode deducts per CALENDAR day, weekends included, at månadslön × 12 / 365. ... Sick day 15+ is always priced at the calendar rate.",
  )
  conv_one_off_rounding = SourceRef(
    "convention",
    _accounted("calculation-policy"),
    at="88-94",
    quote="truncate: belopp × procent, öretal bortfaller ... nearest: compatibility with systems that round the one-off tax to the nearest krona",
  )
  conv_day_value = SourceRef(
    "convention",
    _accounted("semesterberedning"),
    at="19-23",
    quote=(
      "sammalöneregeln (monthly): monthly/dailyDivisor + monthly x tillägg; procentregeln (monthly): monthly x 12 x rate / entitled days; procentregeln "
      + "(hourly): hourly x hours_per_week x 52 x rate / entitled"
    ),
  )
  conv_day_value4_6 = SourceRef(
    "convention",
    _accounted("calculation-policy"),
    at="96-107 (vacation_day_value)",
    quote="percent_4_6: 4,6 % of the månadslön per paid day, the value the market (Fortnox, Spiris, K2 exempel 17 b) uses.",
  )
  remeasure_plan = SourceRef(
    "convention",
    _accounted("vacation-liability-plan"),
    at="buildRemeasurePlan",
    quote="The plan from a valuation, the booked specification per employee and the booked balances.",
  )
  conv_sammalone_accrual = SourceRef(
    "convention", _accounted("calculation-engine"), at="879-912", quote="Only the month's earned share accrues: månadslön × tillägg × semesterdagar / 12"
  )
  conv_vacation_deduction = SourceRef(
    "convention",
    _accounted("vacation-days-pay"),
    at="19-23",
    quote="the salary for the days goes (one dagslön per day off, the engine's day: månadslön / dagdivisor) and the semesterlön comes",
  )


def at(source: SourceRef, *, at: str | None = None, quote: str | None = None) -> SourceRef:
  """The source with another place or quote."""
  return replace(source, at=at or source.at, quote=quote or source.quote)


def scenario_test_name(s: Scenario[Any, Any]) -> str:
  """The test name: id and title."""
  return f"{s.id} {s.title}"


def scenario_params(scenarios: Sequence[Scenario[Any, Any]]) -> list[Any]:
  """The pytest params of one area: a todo scenario waits for an engine capability (todo_reason) and is not run, a
  suspected engine bug is a strict xfail. SCENARIO_SHOW_BUGS=1 runs the suspected bugs as plain tests, to see the
  diff."""
  show_bugs = bool(os.environ.get("SCENARIO_SHOW_BUGS"))
  return [
    pytest.param(
      s,
      id=scenario_test_name(s),
      marks=[pytest.mark.xfail(strict=True, reason=f"suspected engine bug: {s.note}")] if s.status == "engine-bug" and not show_bugs else [],
    )
    for s in scenarios
    if s.status != "todo"
  ]
