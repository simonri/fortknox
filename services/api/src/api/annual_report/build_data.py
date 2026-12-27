"""The årsredovisning of a räkenskapsår as data (src/lib/bokslut/arsredovisning/build-data.ts): the statements, the
förvaltningsberättelse, the notes and what the user must fix before the document is filed. What the user writes (description,
important_events, resultatdisposition, säkerheter, ...) is pre-filled with text they can replace.

The resultat- and balansräkning are rendered at ÅRL post level from the K2 mapping that drives the iXBRL filing, never from
per-account rows: Bolagsverket rejects statements with kontonummer."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report import company_facts_repository, repository
from api.annual_report.asset_note_figures import PeriodLike
from api.annual_report.balance_file_year import BalanceFileYearNotUsed, BalanceFileYearRead, BooksYear, holds_only_opening_balances, load_balance_file_years
from api.annual_report.disclosures.evaluation import normalize_disclosure_answers
from api.annual_report.disclosures.facts import DisclosureFacts, collect_disclosure_facts
from api.annual_report.disclosures.types import DisclosureAnswers
from api.annual_report.disposition_text import disposition_text
from api.annual_report.equity_kinds import USER_CLASSIFIABLE_KINDS, EquityMovementKind
from api.annual_report.equity_specification import ReportEquityYear, k2_equity_posts, load_equity_specification
from api.annual_report.ixbrl.k2_mapper import K2MappingResult, k2_legal_form_of, map_trial_balances_to_k2
from api.annual_report.k2_notes import build_k2_notes
from api.annual_report.k3_notes import build_k3_notes
from api.annual_report.k3_presentation import k3_equity_posts, to_k3_presentation
from api.annual_report.multi_year_overview import build_equity_changes, build_flerarsoversikt, post_amount
from api.annual_report.narrative_service import NarrativeRow, get_narrative
from api.annual_report.note_overrides import apply_note_overrides, normalize_note_overrides
from api.annual_report.register_disclosures import RegisterDisclosureTexts, register_override_warnings
from api.annual_report.report_notes import NoteInputs, ShareCapital, share_capital_of
from api.annual_report.repository import FiscalYear
from api.annual_report.statement_rows import build_br_rows, build_rr_rows
from api.annual_report.trial_balance import TrialBalancePair
from api.annual_report.types import ArsredovisningData, EquitySpecification, MemberDisclosures, ReportDisclosures, ReportPeriod, StatementRow
from api.bookkeeping.period_service import pick_previous_fiscal_period
from api.closing import service as closing
from api.common.error_messages import get_error_message
from api.common.port_stub import PortStub
from api.companies.accounting_framework import AccountingFrameworkSource, PreviousYearFramework, get_fiscal_period_framework, previous_year_framework_of
from api.corporate import service as corporate
from api.reports import service as reports
from api.reports.cash_flow_tax import CashFlowTaxAllocationError

_ZERO = Decimal(0)

# The model drops these when the statement is left out by choice (cash-flow-omission): a failure to build a statement the
# document leaves out is nothing the user has to fix.
K3_CASH_FLOW_FAILED_WARNING = (
  "Kassaflödesanalysen kunde inte genereras automatiskt. Kontrollera att ingående och utgående saldo på 19xx finns och kör om bokslutet."
)
K3_CASH_FLOW_TAX_ALLOCATION_WARNING = cast(str, get_error_message(CashFlowTaxAllocationError()))

_CASH_FLOW_PARTS = (
  "period_start",
  "period_end",
  "lopande",
  "investerings",
  "finansierings",
  "total_cash_flow",
  "unclassified_accounts",
  "reconciliation",
)
_EVENTS_AFTER_REQUIREMENT = "not.handelser_efter_balansdagen"


def k3_contents_notice(has_cash_flow: bool) -> str:
  """The K3 notice enumerating what the PDF contains."""
  contents = "kassaflödesanalys, förändring av eget kapital och utökade noter" if has_cash_flow else "förändring av eget kapital och utökade noter"
  return (
    "Bolaget redovisar enligt K3 (BFNAR 2012:1). Soliditeten är beräknad med 79,4 % av obeskattade reserver inräknat i eget kapital. "
    + f"PDF:en innehåller {contents}: granska innehållet mot er specifika redovisning innan inlämning."
  )


@dataclass(frozen=True)
class ComparisonYear:
  """The year ending the day before the report's starts."""

  id: str
  period_start: str
  period_end: str
  # False when its trial balances could not be built: the statements then carry no comparison column.
  loaded: bool


@dataclass(frozen=True)
class AnnualReportStatements:
  """The statements the report was built from, handed on so the iXBRL input reuses them. Not part of the data, which is
  versioned and hashed: this is only how it was computed."""

  mapping: K2MappingResult
  comparison: ComparisonYear | None


@dataclass(frozen=True)
class K3BuildContext:
  """What a K3 report hands the model for the steps that need the size class and the compliance profile."""

  # public_company is the profile's answer, which the model fills in.
  facts: DisclosureFacts
  answers: DisclosureAnswers
  # What is known about the previous year's framework (the first-K3-year check).
  previous_year: PreviousYearFramework


@dataclass(frozen=True)
class ArsredovisningBuild:
  data: ArsredovisningData
  statements: AnnualReportStatements
  # K3 only.
  k3: K3BuildContext | None
  # The figures the K2 Aktiekapital note prints, so the iXBRL document can tag its amount; None without such a note.
  share_capital: ShareCapital | None
  # A company default or fallback is not a confirmed choice for the year.
  framework_source: AccountingFrameworkSource


@dataclass(frozen=True)
class _TrialBalances:
  current: TrialBalancePair
  # Per earlier year of the flerårsöversikt, and the comparison year; None when it could not be built.
  earlier: Mapping[str, TrialBalancePair | None]
  warnings: list[str]
  # Faults that make the document wrong as filed.
  errors: list[str]


def _equity_movement_overrides(value: Any) -> dict[str, EquityMovementKind]:
  """The stored classifications, keeping only kinds a user may assign."""
  if not isinstance(value, Mapping):
    return {}
  return {entry_id: kind for entry_id, kind in value.items() if isinstance(kind, str) and kind in USER_CLASSIFIABLE_KINDS}


def _k3_disclosure_answers(narrative: Mapping[str, Any]) -> DisclosureAnswers:
  """The stored answers to the disclosure matrix. A text written for the note on väsentliga händelser efter balansdagen before
  the matrix existed (note_overrides) stands as the answer until the question is answered, so no user text is dropped."""
  answers = normalize_disclosure_answers(narrative.get("disclosure_answers"))
  legacy = normalize_note_overrides(narrative.get("note_overrides")).get("vasentliga_handelser_efter_balansdagen")
  if _EVENTS_AFTER_REQUIREMENT in answers or not legacy:
    return answers
  return {**answers, _EVENTS_AFTER_REQUIREMENT: {"applies": True, "text": legacy}}


async def _trial_balance_pair(session: AsyncSession, company_id: UUID, fiscal_period_id: str, chart: list[dict[str, Any]]) -> TrialBalancePair:
  """`exclude-final` keeps booked depreciation, appropriations and tax: only the result-closing entry is left out, also when the
  previous system booked it and it arrived by SIE import."""
  full = await reports.generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="include", chart=chart)
  pre_closing = await reports.generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="exclude-final", chart=chart)
  return TrialBalancePair(full["rows"], pre_closing["rows"])


async def _load_trial_balances(
  session: AsyncSession, company_id: UUID, period: FiscalYear, comparison: FiscalYear | None, earlier_years: Sequence[FiscalYear]
) -> _TrialBalances:
  """Every trial balance once per year and variant, on one read of the chart. An earlier year that cannot be built never blocks the document (a partial SIE
  import can leave it without IB continuity). One that came in as an SIE balance file holds only its ingående balans in the books:
  its figures are read from the file (balance_file_year.py), and a file that cannot be read blocks, because the books alone would
  give that year's opening as its close."""
  chart = await reports.fetch_trial_balance_chart(session, company_id)
  current = await _trial_balance_pair(session, company_id, period.id, chart)
  years = {year.id: year for year in ([comparison] if comparison else []) + list(earlier_years)}
  pairs: dict[str, TrialBalancePair | None] = {}
  for year in years.values():
    try:
      async with session.begin_nested():
        pairs[year.id] = await _trial_balance_pair(session, company_id, year.id, chart)
    except Exception:
      pairs[year.id] = None

  only_openings = {
    year.id: BooksYear(year.id, year.period_start, year.period_end, pair.full)
    for year in years.values()
    if (pair := pairs[year.id]) and holds_only_opening_balances(pair.full)
  }
  warnings: list[str] = []
  errors: list[str] = []
  for period_id, reading in (await load_balance_file_years(session, company_id, list(only_openings.values()))).items():
    name = years[period_id].name
    if isinstance(reading, BalanceFileYearRead):
      pairs[period_id] = reading.pair
      warnings.append(
        f"Räkenskapsåret {name} har bara ingående balanser i Fortknox, så dess belopp är hämtade ur den importerade SIE-filens utgående balanser och "
        + f"resultat ({reading.filename}). Stäm av jämförelsesiffrorna mot föregående års fastställda årsredovisning."
      )
    elif isinstance(reading, BalanceFileYearNotUsed):
      # An empty year has its own warning (saknar bokföring).
      if only_openings[period_id].rows:
        warnings.append(
          f"Räkenskapsåret {name} har bara ingående balanser i Fortknox, så dess belopp visar årets ingående balanser och ett resultat på 0 kr. Den "
          + f"importerade SIE-filen ({reading.filename}) kan inte användas i stället: {reading.reason}. Bokför året eller importera det med "
          + "verifikationer innan årsredovisningen lämnas in."
        )
    else:
      errors.append(
        f"Den importerade SIE-filen för räkenskapsåret {name} ({reading.filename}) kunde inte läsas, så årets jämförelsesiffror kan inte tas fram. "
        + "Försök igen, och kontakta supporten om felet kvarstår."
      )

  if comparison:
    previous = pairs[comparison.id]
    if previous is None:
      warnings.append(
        "Jämförelsesiffror kunde inte hämtas för föregående räkenskapsår, balans- och resultaträkningen visas utan jämförelseår. Kontrollera det "
        + "föregående årets bokföring."
      )
    # A year that exists but holds no bookkeeping gives an all-zero comparison column, not a missing one: say so instead of
    # printing 0 kr silently.
    elif not previous.full and not previous.pre_closing:
      warnings.append(
        f"Föregående räkenskapsår ({comparison.name}) saknar bokföring i Fortknox, så jämförelsesiffrorna visar 0 kr. ÅRL 3 kap. 5 § kräver föregående "
        + "års belopp för varje post. Bokför eller SIE-importera året innan årsredovisningen lämnas in; ett klarmarkerat år öppnas igen under "
        + "Inställningar > Bokföring > Räkenskapsår."
      )
  return _TrialBalances(current, pairs, warnings, errors)


async def _employees(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """The employees the medelantal note counts; none when they cannot be read, as Accounted does."""
  try:
    async with session.begin_nested():
      return await repository.employment_windows(session, company_id)
  except SQLAlchemyError:
    return []


async def _cash_flow(session: AsyncSession, company_id: UUID, fiscal_period_id: str, warnings: list[str]) -> dict[str, Any] | None:
  """The K3 kassaflödesanalys, without the fiscal_period_id the report already carries; a failure is a warning (a partial SIE
  import can leave 1xxx without an IB row)."""
  try:
    async with session.begin_nested():
      cash_flow = await reports.generate_kassaflodesanalys(session, company_id, fiscal_period_id)
  except PortStub:
    raise
  except CashFlowTaxAllocationError:
    warnings.append(K3_CASH_FLOW_TAX_ALLOCATION_WARNING)
    return None
  except Exception:
    warnings.append(K3_CASH_FLOW_FAILED_WARNING)
    return None
  return {part: cash_flow[part] for part in _CASH_FLOW_PARTS}


def _six_months_after(period_end: str) -> str:
  """period_end plus six calendar months as `setUTCMonth` counts them: a day the month lacks runs into the next."""
  end = date.fromisoformat(period_end)
  year, month = divmod(end.year * 12 + end.month - 1 + 6, 12)
  return (date(year, month + 1, 1) + timedelta(end.day - 1)).isoformat()


def _meeting_warning(agm_date: str | None, period_end: str, is_forening: bool) -> str | None:
  """The adopting meeting is the årsstämma of an aktiebolag (ABL 7 kap. 10 §) or the ordinarie föreningsstämma of an ekonomisk
  förening (EFL 6 kap. 9 §): held after the räkenskapsår ends and within six months of it (ÅRL 8 kap 3 §)."""
  meeting = "föreningsstämma" if is_forening else "årsstämma"
  if not agm_date:
    return f"Datum för {meeting} saknas. Fastställelseintyget i PDF:en lämnas tomt på datumraden tills det fylls i nedan."
  if agm_date <= period_end:
    return (
      f"Datum för {meeting} ({agm_date}) ligger på eller före räkenskapsårets slut ({period_end}): fastställelseintyget blir juridiskt felaktigt. "
      + "Kontrollera datumet."
    )
  deadline = _six_months_after(period_end)
  if agm_date > deadline:
    meeting_rule = "Ordinarie föreningsstämma ska hållas inom 6 månader från räkenskapsårets slut (EFL 6 kap. 9 §)"
    if not is_forening:
      meeting_rule = "Årsstämman ska hållas inom 6 månader från räkenskapsårets slut (ABL 7 kap. 10 §)"
    return f"Datum för {meeting} ({agm_date}) är efter 6-månadersgränsen ({deadline}). {meeting_rule}."
  return None


def _form_warnings(entity_type: str, framework: str, has_cash_flow: bool) -> list[str]:
  """What the document template does not cover for the company's form and framework."""
  warnings: list[str] = []
  if entity_type not in ("aktiebolag", "ekonomisk_forening", "unknown"):
    warnings.append(
      "Den här årsredovisningen genereras med K2-mallen (BFNAR 2016:10) som standard. För K3- eller annan företagsform kan strukturen behöva justeras "
      + "manuellt innan inlämning."
    )
  if entity_type == "ekonomisk_forening" and framework == "k3":
    warnings.append(
      "K3-dokumentet för ekonomisk förening använder aktiebolagets uppställning för förändringar i eget kapital: granska insatsposterna manuellt innan "
      + "inlämning."
    )
  if entity_type == "aktiebolag" and framework == "k3":
    warnings.append(k3_contents_notice(has_cash_flow))
  if entity_type == "unknown":
    warnings.append(
      "Företagsform saknas i inställningarna (Inställningar → Bokföring → Moms och skatt), och bara supporten kan ändra den: kontakta supporten för "
      + "att få rätt redovisningsprinciper i not 1."
    )
  return warnings


def _member_disclosures(narrative: Mapping[str, Any]) -> MemberDisclosures:
  """ÅRL 6 kap. 3 §: what an ekonomisk förening states."""
  return {
    "member_count_change": narrative.get("member_count_change"),
    "insatser_repayable_next_year": narrative.get("insatser_repayable_next_year"),
    "forlagsinsatser_dividend_right": narrative.get("forlagsinsatser_dividend_right"),
    "forlagsinsatser_redeemable_two_years": narrative.get("forlagsinsatser_redeemable_two_years"),
  }


def _disclosures(
  narrative: Mapping[str, Any], register_texts: RegisterDisclosureTexts | None, members: MemberDisclosures | None, framework: str
) -> ReportDisclosures:
  """The narrative's own disclosure fields. A key that applies to some reports only is absent from the others, which keeps their
  content hash."""
  disclosures: dict[str, Any] = {
    field: narrative.get(field)
    for field in (
      "long_term_debt_over_five_years",
      "securities_pledged",
      "contingent_liabilities",
      "parent_company_name",
      "parent_company_org_number",
      "parent_company_city",
    )
  }
  if register_texts:
    disclosures["from_registers"] = register_texts
  disclosures["medelantal_anstallda_override"] = narrative.get("medelantal_anstallda_override")
  disclosures |= members or {}
  disclosures["omit_kassaflodesanalys"] = bool(narrative.get("omit_kassaflodesanalys"))
  disclosures["kassaflodesanalys_omission_confirmed"] = bool(narrative.get("kassaflodesanalys_omission_confirmed"))
  if framework == "k3":
    disclosures["disclosure_answers"] = _k3_disclosure_answers(narrative)
    disclosures["equity_movement_overrides"] = _equity_movement_overrides(narrative.get("equity_movement_overrides"))
    disclosures["equity_statement_separate"] = bool(narrative.get("equity_statement_separate"))
  disclosures["confirmations"] = {
    field: bool(narrative.get(f"{field}_confirmed"))
    for field in ("long_term_debt_over_five_years", "securities_pledged", "contingent_liabilities", "parent_company")
  }
  return cast(ReportDisclosures, disclosures)


def _equity_below_half_share_capital(equity_liabilities: Sequence[StatementRow]) -> bool:
  """ABL 25 kap. 13 §."""
  held = {row["semantic_key"]: row["current"] for row in equity_liabilities if "semantic_key" in row}
  share_capital, equity = held.get("balance_sheet_share_capital"), held.get("balance_sheet_equity_total")
  return share_capital is not None and equity is not None and share_capital > 0 and equity * 2 < share_capital


def _report_period(year: FiscalYear) -> ReportPeriod:
  return {"id": year.id, "name": year.name, "period_start": year.period_start, "period_end": year.period_end}


def _period_row(year: FiscalYear) -> dict[str, Any]:
  return {**_report_period(year), "previous_period_id": year.previous_period_id}


def _written(overrides: Mapping[str, Any], narrative: Mapping[str, Any], field: str, generated: str) -> str:
  """The caller's text, else the stored one, else the generated one. An empty text is a text."""
  return next((text for source in (overrides, narrative) if (text := source.get(field)) is not None), generated)


async def build_arsredovisning_data(
  session: AsyncSession, company_id: UUID, fiscal_period_id: UUID | str, overrides: Mapping[str, Any] | None = None
) -> ArsredovisningData:
  """`overrides`: förvaltningsberättelse fields that win over the stored narrative."""
  return (await build_arsredovisning_report(session, company_id, fiscal_period_id, overrides)).data


async def build_arsredovisning_report(
  session: AsyncSession, company_id: UUID, fiscal_period_id: UUID | str, overrides: Mapping[str, Any] | None = None
) -> ArsredovisningBuild:
  """build_arsredovisning_data plus the statements it was computed from. Raises LookupError for a fiscal period that is not the
  company's."""
  overrides = overrides or {}
  years = await repository.fiscal_years(session, company_id)
  index = next((i for i, year in enumerate(years) if year.id == str(fiscal_period_id)), None)
  if index is None:
    raise LookupError("Fiscal period not found")
  period = years[index]
  company = await company_facts_repository.company_facts(session, company_id)
  stored: NarrativeRow | None = await get_narrative(session, company_id, UUID(period.id))
  narrative: Mapping[str, Any] = stored or {}
  # The framework of THIS räkenskapsår (BFNAR 2012:4), never the company's current choice: a later switch must not rebuild an
  # earlier year.
  year_framework = await get_fiscal_period_framework(session, company_id, period.id)
  framework = year_framework.framework
  # Avtal och åtaganden writes the säkerheter, eventualförpliktelser and parent texts; the narrative overrides them.
  register_texts: RegisterDisclosureTexts | None = await corporate.load_register_note_texts(session, company_id, period.period_end)

  # The link when it is adjacent, the date otherwise, never across a gap.
  adjacent = pick_previous_fiscal_period(_period_row(period), [_period_row(year) for year in years])
  comparison = next((year for year in years if adjacent and year.id == adjacent["id"]), None)
  overview_years = years[max(0, index - 3) : index + 1]
  trial_balances = await _load_trial_balances(session, company_id, period, comparison, overview_years[:-1])
  tb, previous_tb = trial_balances.current, trial_balances.earlier.get(comparison.id) if comparison else None

  # One equity table for every year the document presents (ÅRL 3 kap. 10 a-10 b §§).
  legal_form = k2_legal_form_of(company.entity_type)
  is_forening = company.entity_type == "ekonomisk_forening"
  # A year with no closing entry yet still has its result on the result accounts: it is previewed with Årets resultat from the
  # income statement, and completeness keeps the report from being locked until the close is booked.
  mapping = map_trial_balances_to_k2(tb, previous_tb, legal_form=legal_form, current_year_open=not period.is_closed and not period.closing_entry_id)
  # K3's own balance sheet posts (K3 4.3, ÅRL bilaga 1), carved out of the K2 posts: the K2 mapping stays the source of every
  # total, the resultatdisposition and the iXBRL.
  presented = to_k3_presentation(mapping, tb.full, previous_tb.full if previous_tb else None) if framework == "k3" else mapping

  # ÅRL 6 kap. 2 § andra stycket, K3 6.3: from the year's verifikat, tied to the balance sheet.
  equity_specification: EquitySpecification = await load_equity_specification(
    session,
    company_id,
    posts=k3_equity_posts(legal_form) if framework == "k3" else k2_equity_posts(legal_form),
    current=ReportEquityYear(_report_period(period), tb.full),
    previous=ReportEquityYear(_report_period(comparison), previous_tb.full) if comparison and previous_tb else None,
    balance_sheet=presented,
    current_year_derived=mapping.current_year_derived is not None,
    overrides=_equity_movement_overrides(narrative.get("equity_movement_overrides")),
    placement="separate_statement" if framework == "k3" and narrative.get("equity_statement_separate") else "management_report",
    # A K2 report names the rows as the K2 taxonomy does; the report says so itself, so a version locked before those labels
    # keeps the ones it was signed with.
    row_labels="k2" if framework == "k2" else None,
  )

  assets = await closing.list_assets(session, company_id)
  inputs = NoteInputs(
    company=company,
    period=PeriodLike(period.id, period.period_start, period.period_end),
    periods=[PeriodLike(year.id, year.period_start, year.period_end) for year in years],
    narrative=narrative,
    tb_full_rows=tb.full,
    register_texts=register_texts,
    assets=assets,
    employees=await _employees(session, company_id),
  )
  cash_flow: dict[str, Any] | None = None
  share_capital: ShareCapital | None = None
  fixed_asset_note_from_register = False
  if framework == "k3":
    notes, fixed_asset_note_from_register = await build_k3_notes(session, company_id, inputs)
    # User-edited note texts are K3 only: the K2 notes feed the iXBRL filing, which this path does not cover.
    entries = apply_note_overrides(notes.entries, normalize_note_overrides(narrative.get("note_overrides")))
    # K2 mindre företag is exempt from the kassaflödesanalys (BFNAR 2016:10 punkt 5.2).
    cash_flow = await _cash_flow(session, company_id, period.id, notes.warnings)
  else:
    notes = await build_k2_notes(session, company_id, inputs, balance_sheet=mapping.br, framework_switch_reason=year_framework.change_reason)
    entries = notes.entries
    if company.entity_type in ("aktiebolag", "unknown"):
      share_capital = share_capital_of(company)

  balance_sheet = build_br_rows(presented)
  k3: K3BuildContext | None = None
  if framework == "k3":
    k3 = K3BuildContext(
      facts=collect_disclosure_facts(
        tb_full_rows=tb.full,
        assets=assets,
        equity_specification=equity_specification,
        fixed_asset_note_from_register=fixed_asset_note_from_register,
        equity_below_half_share_capital=_equity_below_half_share_capital(balance_sheet.equity_liabilities),
        public_company=None,
      ),
      answers=_k3_disclosure_answers(narrative),
      previous_year=await previous_year_framework_of(session, company_id, comparison.id if comparison else None),
    )

  # The mapping's warnings carry the signals that keep a document that cannot be filed from Bolagsverket: unmapped accounts,
  # a resultaträkning that does not meet 2099, obalans, reclassified balances to review.
  meeting_warning = _meeting_warning(narrative.get("agm_date"), period.period_end, is_forening)
  warnings = [
    *trial_balances.warnings,
    *presented.warnings,
    *notes.warnings,
    *equity_specification["warnings"],
    *register_override_warnings(narrative, register_texts),
    *_form_warnings(company.entity_type, framework, cash_flow is not None),
    *([meeting_warning] if meeting_warning else []),
  ]
  errors = [*trial_balances.errors, *notes.errors]

  members = _member_disclosures(narrative) if is_forening else None
  proposed_dividend = narrative.get("proposed_dividend") or _ZERO
  distributable = mapping.totals.fritt_eget_kapital.current
  data: ArsredovisningData = {
    "company": {
      "name": company.name,
      "org_number": company.org_number,
      "entity_type": company.entity_type,
      # Without a säte the report carries none, and completeness refuses to finalise it.
      "registered_office": company.registered_office,
    },
    "fiscal_period": _report_period(period),
    "previous_period": _report_period(comparison) if comparison and previous_tb else None,
    "accounting_framework": framework,
    "forvaltningsberattelse": {
      "description": _written(
        overrides,
        narrative,
        "description",
        f"{company.name} bedriver verksamhet enligt ändamålet i föreningens stadgar."
        if is_forening
        else f"{company.name} bedriver verksamhet enligt verksamhetsbeskrivningen i bolagsordningen.",
      ),
      "important_events": _written(
        overrides, narrative, "important_events", "Inga väsentliga händelser utöver löpande verksamhet har inträffat under räkenskapsåret."
      ),
      "kontrollbalans_required": overrides.get("kontrollbalans_required") or False,
      "flerarsoversikt": build_flerarsoversikt(overview_years, mapping, comparison.id if comparison and previous_tb else None, trial_balances.earlier),
      "egen_kapital_changes": build_equity_changes(mapping),
      # The board's own text, else a sentence that states the table's amounts: never "balanseras i ny räkning" beside a
      # dividend.
      "resultatdisposition": stated
      if (stated := overrides.get("resultatdisposition")) is not None
      else disposition_text(narrative.get("resultatdisposition"), proposed_dividend=proposed_dividend, total=distributable),
      "proposed_dividend": proposed_dividend,
      "resultatdisposition_amounts": {
        "retained_earnings": post_amount(mapping.br, "BalanseratResultat"),
        "share_premium_reserve": post_amount(mapping.br, "Overkursfond"),
        "current_year_result": post_amount(mapping.br, "AretsResultatEgetKapital"),
        "total": distributable,
        "proposed_dividend": proposed_dividend,
        "carried_forward": distributable - proposed_dividend,
      },
      "agm_date": narrative.get("agm_date"),
      "agm_disposition_outcome": narrative.get("agm_disposition_outcome"),
      "agm_disposition_decision": narrative.get("agm_disposition_decision"),
    },
    "resultatrakning": build_rr_rows(mapping),
    "warnings": warnings,
    "balansrakning": {
      "assets": balance_sheet.assets,
      "total_assets": mapping.totals.tillgangar.current,
      "total_assets_previous": mapping.totals.tillgangar.previous,
      "equity_liabilities": balance_sheet.equity_liabilities,
      "total_equity_liabilities": mapping.totals.eget_kapital_skulder.current,
      "total_equity_liabilities_previous": mapping.totals.eget_kapital_skulder.previous,
    },
    "noter": entries,
    "equity_specification": equity_specification,
    # Populated by the signature flow.
    "signatures": [],
    "disclosures": _disclosures(narrative, register_texts, members, framework),
  }
  # Keys only the reports they concern carry: an absent key keeps the content hash of every other report unchanged.
  if derived := mapping.current_year_derived:
    data["result_pending_close"] = {"result": derived.result, "carried_in": derived.carried_in}
  if narrative.get("flerarsoversikt_tkr") is True:
    data["forvaltningsberattelse"]["flerarsoversikt_tkr"] = True
  if members:
    data["forvaltningsberattelse"]["member_disclosures"] = members
  if errors:
    data["errors"] = errors
  if cash_flow:
    data["kassaflodesanalys"] = cash_flow

  return ArsredovisningBuild(
    data=data,
    statements=AnnualReportStatements(
      mapping=mapping,
      comparison=ComparisonYear(comparison.id, comparison.period_start, comparison.period_end, loaded=previous_tb is not None) if comparison else None,
    ),
    k3=k3,
    share_capital=share_capital,
    framework_source=year_framework.source,
  )
