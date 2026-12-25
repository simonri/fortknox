"""What an årsredovisning still lacks before it can be locked for signature and filed
(src/lib/bokslut/arsredovisning/completeness.ts)."""

from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from typing import Any, NamedTuple, Protocol, cast

from api.annual_report.cash_flow_omission import cash_flow_omission_issues
from api.annual_report.compliance_types import (
  AnnualReportComplianceIssue,
  AnnualReportDisclosureState,
  AnnualReportEligibilityResult,
  AnnualReportProfile,
  AnnualReportValidationResult,
  AnnualReportValidationStage,
  compliance_issue,
)
from api.annual_report.disclosures.evaluation import disclosure_issues
from api.annual_report.disclosures.types import DisclosureEvaluation
from api.annual_report.dividend_equity import dividend_exceeds_free_equity
from api.annual_report.ixbrl.k2_mapper import ConceptAmounts, K2MappingResult, StatementTotals, k2_legal_form_of
from api.annual_report.k3_release import k3_arsredovisning_enabled, k3_document_covers_form
from api.annual_report.signature_pages import signature_date
from api.annual_report.statement_rows import build_br_rows, build_rr_rows
from api.annual_report.types import ArsredovisningData, StatementRow
from api.bookkeeping.validate_period_duration import exceeds_fiscal_year_cap
from api.closing.plan_calendar import add_months
from api.common.dates import today_iso_stockholm
from api.common.format import format_whole_kr
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.invariants.org_number import normalize_org_number
from api.common.js_json import js_number
from api.common.zod import js_trim
from api.companies.entity_type import is_entity_type, requires_auditor_regardless_of_size, requires_housing_key_ratios
from api.corporate.share_capital_reconciliation import ShareCapitalReconciliation
from api.money import Number, js_math_round, to_double

type Issues = list[AnnualReportComplianceIssue]


class IxbrlStatements(Protocol):
  """The statements of the iXBRL input (ixbrl/types.ts IxbrlArsredovisningInput)."""

  @property
  def rr(self) -> ConceptAmounts: ...
  @property
  def br(self) -> ConceptAmounts: ...
  @property
  def totals(self) -> StatementTotals: ...


class _InputStatements(NamedTuple):
  rr: ConceptAmounts
  br: ConceptAmounts
  totals: StatementTotals


def statements_of(ixbrl: Mapping[str, Any]) -> IxbrlStatements:
  """The statements of api.closing.service.build_ixbrl_input's answer."""
  return _InputStatements(ixbrl["rr"], ixbrl["br"], ixbrl["totals"])


def _parse_iso_date(value: str | None) -> date | None:
  """The calendar day an ISO date or instant starts with; None for anything else."""
  day = (value or "")[:10]
  if not is_iso_date_shaped(day):
    return None
  try:
    return date.fromisoformat(day)
  except ValueError:
    return None


def _whole(amount: Number) -> float:
  return js_math_round(to_double(amount))


def _ore(amount: Number) -> float:
  return js_math_round(to_double(amount) * 100)


def _kr(amount: Number) -> str:
  return f"{format_whole_kr(to_double(amount))} kr"


def _blank(value: str | None) -> bool:
  return not value or not js_trim(value)


def _row_facts(row: StatementRow) -> tuple[object, ...]:
  current, previous = row["current"], row["previous"]
  return (
    row["label"],
    row.get("semantic_key"),
    None if current is None else to_double(current),
    None if previous is None else to_double(previous),
    bool(row.get("is_total")),
    bool(row.get("is_heading")),
    row.get("indent", 0),
  )


def _same_rows(left: Sequence[StatementRow], right: Sequence[StatementRow]) -> bool:
  return [_row_facts(row) for row in left] == [_row_facts(row) for row in right]


def _amount_of(rows: Iterable[StatementRow], semantic_key: str) -> Number | None:
  """The current amount of the first row with the key."""
  return next((row["current"] for row in rows if row.get("semantic_key") == semantic_key), None)


def _result_of(rows: Sequence[StatementRow], semantic_key: str) -> Number | None:
  """Årets resultat by its key, or by its label on a report saved before the keys existed."""
  amounts = [(row, row["current"]) for row in rows if row["current"] is not None]
  by_key = next((amount for row, amount in amounts if row.get("semantic_key") == semantic_key), None)
  return by_key if by_key is not None else next((amount for row, amount in amounts if row["label"] == "Årets resultat"), None)


def _equity_specification_issues(report: ArsredovisningData) -> Issues:
  """The specification of changes in equity must tie to the balance sheet it sits next to (ÅRL 6 kap. 2 § andra stycket:
  "jämfört med föregående års balansräkning"): the books against the balance sheet (integrity_issues, found when it was built),
  the closing total against Summa eget kapital, and every column from opening to closing. A version saved before the specification
  existed carries none and is not checked."""
  spec = report.get("equity_specification")
  if not spec:
    return []
  problems = list(spec.get("integrity_issues") or [])
  equity_total = _amount_of(report["balansrakning"]["equity_liabilities"], "balance_sheet_equity_total")
  closing = to_double(spec["current"]["totals"]["closing"])
  if equity_total is not None and _whole(equity_total) != closing:
    problems.append(f"Utgående eget kapital {js_number(closing)} kr, balansräkningen {js_number(_whole(equity_total))} kr.")
  for year in filter(None, (spec["current"], spec["previous"])):
    for post in year["posts"]:
      explained = to_double(post["opening"]) + sum(to_double(amount or 0) for amount in post["movements"].values())
      if explained != to_double(post["closing"]):
        problems.append(f"{post['label']} {year['name']} summerar inte.")
  if not problems:
    return []
  return [
    compliance_issue(
      "AR-EQUITY-SPECIFICATION-MISMATCH",
      "error",
      "statements",
      f"Specifikationen av förändringar i eget kapital stämmer inte med balansräkningen: {' '.join(problems)}",
      "Kontrollera bokföringen av eget kapital och skapa om årsredovisningen.",
    )
  ]


def _ixbrl_matches(report: ArsredovisningData, ixbrl: IxbrlStatements) -> bool:
  """Whether the iXBRL statements print the PDF's rows. Rendered in the company's equity layout, as the PDF rows were: the
  aktiebolag layout would put an Aktiekapital row against a förening's Medlemsinsatser and fail every K2 förening. A K3 report's
  rows carry K3's own posts (k3_presentation.py): the iXBRL rows are rebuilt the same way, or a K3 document would be checked
  against K2-shaped rows."""
  mapping = K2MappingResult(
    legal_form=k2_legal_form_of(report["company"]["entity_type"]),
    rr=ixbrl.rr,
    br=ixbrl.br,
    totals=ixbrl.totals,
    warnings=[],
    presentation="k3" if report["accounting_framework"] == "k3" else None,
  )
  balance = build_br_rows(mapping)
  return (
    _same_rows(report["resultatrakning"], build_rr_rows(mapping))
    and _same_rows(report["balansrakning"]["assets"], balance.assets)
    and _same_rows(report["balansrakning"]["equity_liabilities"], balance.equity_liabilities)
  )


def validate_statement_integrity(report: ArsredovisningData, ixbrl: IxbrlStatements | None = None) -> Issues:
  issues: Issues = []
  balance_sheet = report["balansrakning"]
  if _ore(balance_sheet["total_assets"]) != _ore(balance_sheet["total_equity_liabilities"]):
    issues.append(compliance_issue("AR-BALANCE-MISMATCH", "error", "statements", "Balansräkningen balanserar inte i årsredovisningen."))

  income_result = _result_of(report["resultatrakning"], "income_statement_result")
  balance_result = _result_of(balance_sheet["equity_liabilities"], "balance_sheet_current_year_result")
  disposition_result = report["forvaltningsberattelse"]["resultatdisposition_amounts"]["current_year_result"]
  if income_result is None or balance_result is None:
    issues.append(compliance_issue("AR-RESULT-MISSING", "error", "statements", "Resultat- eller balansräkningen saknar raden Årets resultat."))
  elif not _ore(income_result) == _ore(balance_result) == _ore(disposition_result):
    issues.append(
      compliance_issue(
        "AR-RESULT-MISMATCH",
        "error",
        "statements",
        "Årets resultat i resultaträkningen stämmer inte med årets resultat i balansräkningen.",
        "Kontrollera att årsredovisningen innehåller bokslutsdispositioner och skatt före resultatstängningen.",
      )
    )

  issues += _equity_specification_issues(report)

  if not report["resultatrakning"] or not balance_sheet["assets"] or not balance_sheet["equity_liabilities"]:
    issues.append(compliance_issue("AR-STATEMENTS-EMPTY", "error", "statements", "Resultat- eller balansräkningen saknar rader."))

  if ixbrl is not None and not _ixbrl_matches(report, ixbrl):
    issues.append(
      compliance_issue(
        "AR-IXBRL-STATEMENT-MISMATCH",
        "error",
        "statements",
        "Beloppen i PDF-underlaget och iXBRL-underlaget stämmer inte överens.",
        "Skapa om årsredovisningen från ett oförändrat bokslut.",
      )
    )
  return issues


def _kontrollbalans_issues(report: ArsredovisningData) -> Issues:
  """ABL 25 kap. 13 §: eget kapital below half the registered aktiekapital obliges the board to draw up a kontrollbalansräkning,
  and the årsredovisning must say that one has been or should be drawn up (swedish-financial-reporting: in
  förvaltningsberättelsen; under K2 in the note on väsentliga händelser efter räkenskapsårets slut when drawn up after
  balansdagen, punkt 18.22; K3 punkt 3.11).

  A warning, never the kontrollbalans_required flag: whether and when the board drew one up is not in the books, and the flag
  prints "upprättats under räkenskapsåret", which is false for one drawn up after balansdagen. Keyed on the balance sheet's own
  Aktiekapital post (2080-2081, the registered capital): without one there is no aktiekapital to test."""
  rows = report["balansrakning"]["equity_liabilities"]
  share_capital = _amount_of(rows, "balance_sheet_share_capital")
  equity = _amount_of(rows, "balance_sheet_equity_total")
  if share_capital is None or equity is None or to_double(share_capital) <= 0:
    return []
  # Below half, compared in öre: exactly half is not below.
  if _ore(equity) * 2 >= _ore(share_capital):
    return []
  disclose = "Upplys i förvaltningsberättelsen om att en kontrollbalansräkning har upprättats eller ska upprättas"
  return [
    compliance_issue(
      "AR-EQUITY-BELOW-HALF-SHARE-CAPITAL",
      "warning",
      "management_report",
      f"Eget kapital enligt balansräkningen ({_kr(equity)}) understiger hälften av det registrerade aktiekapitalet ({_kr(share_capital)}). "
      + "Styrelsen ska då upprätta en kontrollbalansräkning (ABL 25 kap. 13 §).",
      f"{disclose} (K3 punkt 3.11)."
      if report["accounting_framework"] == "k3"
      else f"{disclose}. Har den upprättats efter balansdagen lämnas upplysningen i not om väsentliga händelser efter räkenskapsårets "
      + "slut (K2 punkt 18.22).",
    )
  ]


def _open_year_issues(report: ArsredovisningData, stage: AnnualReportValidationStage) -> Issues:
  """A year with no closing entry yet: the balance sheet shows Årets resultat from the income statement (build_data.py,
  result_pending_close), so the statements tie and a preview is not reported as broken. The figures are the books as they stand:
  bokslut entries not booked yet, and the close's own revaluation of foreign-currency items at balansdagen, still change them, and
  the issue says so. The year still has to be closed before the report is locked: a warning while drafting, an error from the
  signing stage on (the result is never filed unbooked)."""
  pending = report.get("result_pending_close")
  if not pending:
    return []
  carried_in = (
    f" Saldot på konto 2099 vid årets ingång ({_kr(pending['carried_in'])}) är ett tidigare års resultat och visas som Balanserat resultat."
    if _whole(pending["carried_in"]) != 0
    else ""
  )
  draft = stage == "draft"
  return [
    compliance_issue(
      "AR-YEAR-NOT-CLOSED",
      "warning" if draft else "error",
      "statements",
      f"Räkenskapsåret är inte avslutat i bokföringen: årets resultat ({_kr(pending['result'])}) står kvar på resultatkontona. "
      + "Balansräkningen visar det som Årets resultat, så att den går ihop. Siffrorna är preliminära: bokslutstransaktioner som inte är "
      + "bokförda än (till exempel avskrivningar, periodiseringar, bokslutsdispositioner och skatt) och bokslutets omräkning av poster i "
      + f"utländsk valuta på balansdagen ändrar dem.{carried_in}",
      "Inget att rätta i årsredovisningen. Boka bokslutstransaktionerna och genomför bokslutet innan årsredovisningen låses för underskrift."
      if draft
      else "Boka bokslutstransaktionerna, genomför bokslutet för räkenskapsåret och skapa sedan om årsredovisningen.",
    )
  ]


def _share_register_issues(reconciliation: ShareCapitalReconciliation | None) -> Issues:
  """The aktiekapital note prints the number of shares in the company settings; the aktiebok holds the shares themselves. When
  both have a number and they differ, one of them is wrong and only a person knows which: a warning, never a block. A company that
  keeps no aktiebok here is not checked."""
  if reconciliation is None or reconciliation["status"] != "mismatch" or reconciliation["settings_shares"] is None:
    return []
  return [
    compliance_issue(
      "AR-SHARE-COUNT-REGISTER-MISMATCH",
      "warning",
      "notes",
      f"Antal aktier i företagsinställningarna ({format_whole_kr(reconciliation['settings_shares'])}), som aktiekapitalnoten anger, "
      + f"stämmer inte med aktieboken ({format_whole_kr(reconciliation['register_shares'])}).",
      "Kontrollera vilken uppgift som stämmer och rätta den andra under Inställningar → Företaget → Företagsuppgifter eller i aktieboken.",
    )
  ]


def _company_issues(report: ArsredovisningData, profile: AnnualReportProfile, period_start: date | None, period_end: date | None) -> Issues:
  issues: Issues = []
  period = report["fiscal_period"]
  if not period_start or not period_end or period_start > period_end:
    issues.append(
      compliance_issue(
        "AR-FISCAL-PERIOD-INVALID",
        "error",
        "company",
        "Räkenskapsårets start- och slutdatum är ogiltiga.",
        "Korrigera räkenskapsåret i företagsinställningarna.",
      )
    )
  elif exceeds_fiscal_year_cap(period["period_start"], period["period_end"]):
    issues.append(
      compliance_issue(
        "AR-FISCAL-PERIOD-TOO-LONG",
        "error",
        "company",
        "Räkenskapsåret är längre än 18 månader.",
        "Korrigera räkenskapsåret innan årsredovisningen upprättas.",
      )
    )
  if report["accounting_framework"] == "k2" and not profile["k2_assessment_confirmed_at"]:
    issues.append(
      compliance_issue(
        "AR-K2-ASSESSMENT-UNCONFIRMED",
        "error",
        "scope",
        "Bedömningen att bolaget får använda K2 är inte uttryckligen bekräftad.",
        "Besvara frågorna om omfattning och regelverk och spara bedömningen.",
      )
    )
  company = report["company"]
  if _blank(company["name"]):
    issues.append(compliance_issue("AR-COMPANY-NAME", "error", "company", "Företagsnamn saknas."))
  if not normalize_org_number(company["org_number"]):
    issues.append(compliance_issue("AR-COMPANY-ORGNR", "error", "company", "Ett giltigt organisationsnummer saknas.", "Komplettera företagsinställningarna."))
  # registered_office is the säte, never the postal town: None means the company has none stored, and the report is not finalised
  # without it.
  if _blank(company["registered_office"]):
    issues.append(
      compliance_issue(
        "AR-COMPANY-REGISTERED-OFFICE",
        "error",
        "company",
        "Företagets registrerade säte saknas.",
        "Ange säte under Inställningar → Företaget → Företagsuppgifter. Sätet är kommunen där företaget är registrerat och kan skilja sig "
        + "från orten i postadressen.",
      )
    )
  return issues


def _management_report_issues(report: ArsredovisningData, profile: AnnualReportProfile) -> Issues:
  issues: Issues = []
  management = report["forvaltningsberattelse"]
  for text, code, message in (
    (management["description"], "AR-MANAGEMENT-DESCRIPTION", "Verksamhetsbeskrivning saknas."),
    (management["important_events"], "AR-MANAGEMENT-EVENTS", "Uppgift om väsentliga händelser saknas."),
    (management["resultatdisposition"], "AR-MANAGEMENT-DISPOSITION", "Styrelsens förslag till resultatdisposition saknas."),
  ):
    if _blank(text):
      issues.append(compliance_issue(code, "error", "management_report", message))
  disposition = management["resultatdisposition_amounts"]
  if dividend_exceeds_free_equity(disposition["proposed_dividend"], disposition["total"]):
    issues.append(
      compliance_issue(
        "AR-DIVIDEND-EXCEEDS-EQUITY",
        "error",
        "management_report",
        "Föreslagen utdelning överstiger det fria egna kapitalet.",
        "Sänk utdelningen och kontrollera resultatdispositionen.",
      )
    )
  if to_double(disposition["proposed_dividend"]) > 0 and profile["dividend_prudence_confirmed"] is not True:
    issues.append(
      compliance_issue(
        "AR-DIVIDEND-PRUDENCE-UNCONFIRMED",
        "error",
        "management_report",
        "Försiktighetsregeln för föreslagen utdelning är inte bekräftad.",
        # The rule lives in the law of the form: ABL 17 kap. 3 § for an aktiebolag, EFL 12 kap. 4 § for an ekonomisk förening.
        "Bedöm föreningens konsolideringsbehov, likviditet, ställning och risker enligt 12 kap. 4 § lagen om ekonomiska föreningar."
        if report["company"]["entity_type"] == "ekonomisk_forening"
        else "Bedöm bolagets kapitalbehov, likviditet, ställning och risker enligt ABL 17 kap. 3 §.",
      )
    )
  if not profile["narrative_confirmed_at"]:
    issues.append(
      compliance_issue(
        "AR-MANAGEMENT-UNCONFIRMED",
        "error",
        "management_report",
        "Förvaltningsberättelsens texter är inte uttryckligen granskade.",
        "Granska texterna och markera dem som bekräftade.",
      )
    )
  return issues + _kontrollbalans_issues(report)


def _confirmation_issues(disclosures: AnnualReportDisclosureState) -> Issues:
  """Each confirmation is a checkbox under "Lagstadgade upplysningar" on the årsredovisning page, persisted by "Spara texten". Say
  so: a bare "är inte bekräftad" left a real user hunting for the switch."""
  return [
    compliance_issue(code, "error", "notes", message, f'Kryssa i "{checkbox}" under Lagstadgade upplysningar och klicka på Spara texten.')
    for confirmed, code, message, checkbox in (
      (
        disclosures["long_term_debt_over_five_years_confirmed"],
        "AR-NOTE-LONG-DEBT-UNCONFIRMED",
        "Uppgiften om långfristiga skulder som förfaller efter mer än fem år är inte bekräftad.",
        "Jag har kontrollerat uppgiften",
      ),
      (
        disclosures["securities_pledged_confirmed"],
        "AR-NOTE-SECURITIES-UNCONFIRMED",
        "Uppgiften om ställda säkerheter är inte bekräftad.",
        "Jag har kontrollerat ställda säkerheter",
      ),
      (
        disclosures["contingent_liabilities_confirmed"],
        "AR-NOTE-CONTINGENT-UNCONFIRMED",
        "Uppgiften om eventualförpliktelser är inte bekräftad.",
        "Jag har kontrollerat eventualförpliktelser",
      ),
      (
        disclosures["parent_company_confirmed"],
        "AR-NOTE-PARENT-UNCONFIRMED",
        "Uppgiften om koncern- och moderföretagsförhållanden är inte bekräftad.",
        "Jag har kontrollerat koncernförhållandet",
      ),
    )
    if not confirmed
  ]


def _k3_issues(report: ArsredovisningData) -> Issues:
  issues: Issues = []
  # The disclosure matrix (disclosures/) evaluated by the model: one error per requirement that is unanswered or outside what
  # Fortknox supports.
  evaluations = report.get("k3_disclosures")
  if evaluations is not None:
    issues += disclosure_issues(cast(list[DisclosureEvaluation], evaluations))
  else:
    issues.append(
      compliance_issue(
        "AR-K3-DISCLOSURES-NOT-EVALUATED",
        "error",
        "notes",
        "K3-upplysningarna har inte kontrollerats för den här årsredovisningen.",
        "Skapa om årsredovisningen.",
      )
    )
  # The K3 document is released only for the form it is built for (the aktiebolag, k3_release.py): for any other form it stays a
  # granskningsutkast whatever the flag says.
  entity_type = report["company"]["entity_type"]
  if not k3_document_covers_form(entity_type):
    issues.append(
      compliance_issue(
        "AR-K3-DRAFT-ONLY",
        "error",
        "scope",
        "Fortknox K3-dokument är byggt för aktiebolag och ett granskningsutkast för en bostadsrättsförening: K3 kapitel 38 (nyckeltalen i "
        + "förvaltningsberättelsen och kapitel 38-upplysningarna) finns ännu inte i dokumentet."
        if is_entity_type(entity_type) and requires_housing_key_ratios(entity_type)
        else "Fortknox K3-dokument är byggt för aktiebolag och ett granskningsutkast för den här företagsformen.",
        "Upprätta den slutliga årsredovisningen med redovisningskonsult eller revisor.",
      )
    )
  elif not k3_arsredovisning_enabled():
    issues.append(
      compliance_issue(
        "AR-K3-DRAFT-ONLY",
        "error",
        "scope",
        "Fortknox K3-dokument är ännu ett granskningsutkast och kan inte låsas som en komplett K3-årsredovisning.",
        "K3-årsredovisningen släpps när den har granskats av en redovisningskonsult. Upprätta den slutliga årsredovisningen med "
        + "redovisningskonsult eller revisor tills dess.",
      )
    )
  return issues


def _signer_issues(report: ArsredovisningData, profile: AnnualReportProfile) -> Issues:
  issues: Issues = []
  if not report["signatures"]:
    issues.append(compliance_issue("AR-SIGNERS-MISSING", "error", "signatures", "Styrelsens och eventuell VD:s undertecknare är inte registrerade."))
  if not profile["signer_roster_confirmed_at"]:
    issues.append(
      compliance_issue(
        "AR-SIGNER-ROSTER-UNCONFIRMED",
        "error",
        "signatures",
        "Det är inte bekräftat att samtliga aktuella styrelseledamöter och eventuell VD finns med.",
        "Kontrollera namn och roller mot Bolagsverket och bekräfta undertecknarlistan.",
      )
    )
  return issues


def _chronology_issues(report: ArsredovisningData, period_end: date | None, today: date | None) -> Issues:
  """The dates of the signatures and the årsstämma, against the year, each other and today."""
  issues: Issues = []
  stated_agm_date = report["forvaltningsberattelse"]["agm_date"]
  if any(not signature["signed_at"] for signature in report["signatures"]):
    issues.append(
      compliance_issue("AR-SIGNATURES-INCOMPLETE", "error", "signatures", "Alla registrerade undertecknare har inte ett verifierat underskriftsdatum.")
    )
  if not stated_agm_date:
    issues.append(compliance_issue("AR-AGM-DATE", "error", "agm", "Datum för årsstämman saknas."))
  # signed_at is an instant: its day is the Swedish one, as the PDF and the iXBRL print it (signature_date), never its first ten
  # UTC characters.
  given = [_parse_iso_date(signature_date(signature["signed_at"])) for signature in report["signatures"] if signature["signed_at"]]
  signed = [day for day in given if day is not None]
  if len(signed) < len(given):
    issues.append(compliance_issue("AR-SIGNATURE-DATE-INVALID", "error", "signatures", "Ett underskriftsdatum är ogiltigt."))
  if period_end and any(day <= period_end for day in signed):
    issues.append(
      compliance_issue("AR-SIGNATURE-BEFORE-PERIOD-END", "error", "signatures", "Årsredovisningen har undertecknats innan räkenskapsåret avslutades.")
    )
  if today and any(day > today for day in signed):
    issues.append(compliance_issue("AR-SIGNATURE-IN-FUTURE", "error", "signatures", "Ett underskriftsdatum ligger i framtiden."))
  if not stated_agm_date:
    return issues
  agm_date = _parse_iso_date(stated_agm_date)
  if agm_date is None:
    return [*issues, compliance_issue("AR-AGM-DATE-INVALID", "error", "agm", "Datumet för årsstämman är ogiltigt.")]
  if period_end and agm_date <= period_end:
    issues.append(compliance_issue("AR-AGM-BEFORE-PERIOD-END", "error", "agm", "Årsstämman ligger före räkenskapsårets slut."))
  if today and agm_date > today:
    issues.append(compliance_issue("AR-AGM-IN-FUTURE", "error", "agm", "Datumet för årsstämman ligger i framtiden."))
  if any(day > agm_date for day in signed):
    issues.append(
      compliance_issue("AR-AGM-BEFORE-SIGNATURES", "error", "agm", "Årsstämman har registrerats före den senaste underskriften av årsredovisningen.")
    )
  if period_end and agm_date > add_months(period_end, 6):
    issues.append(
      compliance_issue(
        "AR-AGM-DEADLINE-PASSED",
        "warning",
        "agm",
        "Årsstämman hölls senare än sex månader efter räkenskapsårets slut.",
        "Dokumentera förseningen. En sen årsredovisning ska ändå lämnas in så snart som möjligt.",
      )
    )
  return issues


def _member_issues(report: ArsredovisningData) -> Issues:
  """What the förvaltningsberättelse of an ekonomisk förening must state (ÅRL 6 kap. 3 §)."""
  if report["company"]["entity_type"] != "ekonomisk_forening":
    return []
  issues: Issues = []
  members = report["forvaltningsberattelse"].get("member_disclosures")
  # p. 1: material changes in the number of members.
  if members is None or _blank(members["member_count_change"]):
    issues.append(
      compliance_issue(
        "AR-EF-MEMBER-INFO",
        "error",
        "management_report",
        "Förvaltningsberättelsen saknar uppgift om väsentliga förändringar i medlemsantalet (ÅRL 6 kap. 3 §).",
      )
    )
  # p. 3: when the förening has förlagsinsatser, the förvaltningsberättelse states the right to dividend they carry. The PDF prints
  # "uppgift saknas" for an empty text, which would be a false statement next to a nonzero balance-sheet post.
  forlagsinsatser = _amount_of(report["balansrakning"]["equity_liabilities"], "balance_sheet_forlagsinsatser")
  has_forlagsinsatser = to_double(forlagsinsatser or 0) != 0
  if has_forlagsinsatser and (members is None or _blank(members["forlagsinsatser_dividend_right"])):
    issues.append(
      compliance_issue(
        "AR-EF-FORLAGSINSATSER-DIVIDEND",
        "error",
        "management_report",
        "Föreningen har förlagsinsatser men förvaltningsberättelsen saknar uppgift om den rätt till utdelning som de medför (ÅRL 6 kap. " + "3 §).",
      )
    )
  # p. 2 and 4: the two amounts are statements of fact, so an unanswered one (None) is not read as "inga". The repayable insatser
  # are always asked; the redeemable förlagsinsatser only when the förening has förlagsinsatser, since without any the sum is
  # necessarily nil.
  if members is None or members["insatser_repayable_next_year"] is None or (has_forlagsinsatser and members["forlagsinsatser_redeemable_two_years"] is None):
    issues.append(
      compliance_issue(
        "AR-EF-MEMBER-AMOUNTS",
        "error",
        "management_report",
        "Förvaltningsberättelsen saknar belopp för insatser som ska återbetalas eller förlagsinsatser som ska lösas in (ÅRL 6 kap. 3 §).",
        "Ange beloppen, eller 0 om det inte finns några.",
      )
    )
  return issues


def _filing_issues(
  report: ArsredovisningData, profile: AnnualReportProfile, disclosures: AnnualReportDisclosureState, period_end: date | None, today: date | None
) -> Issues:
  issues = _chronology_issues(report, period_end, today)
  if not disclosures["agm_disposition_outcome"]:
    issues.append(compliance_issue("AR-AGM-DISPOSITION-OUTCOME", "error", "agm", "Årsstämmans beslut om resultatdisposition är inte registrerat."))
  if disclosures["agm_disposition_outcome"] == "alternative_decision" and _blank(disclosures["agm_disposition_decision"]):
    issues.append(compliance_issue("AR-AGM-ALTERNATIVE-MISSING", "error", "agm", "Årsstämmans alternativa beslut om resultatdisposition saknar text."))
  issues += _member_issues(report)
  # EFL 8 kap. 1 §: an ekonomisk förening always has a revisor, so the revisionsberättelse is required whatever the profile answer
  # says.
  entity_type = report["company"]["entity_type"]
  auditor_report_required = profile["auditor_report_required"] or (is_entity_type(entity_type) and requires_auditor_regardless_of_size(entity_type))
  if auditor_report_required and not profile["auditor_report_included"]:
    issues.append(
      compliance_issue(
        "AR-AUDITOR-REPORT-MISSING",
        "error",
        "filing",
        "Revisionsberättelse krävs men är inte markerad som inkluderad i inlämningspaketet.",
      )
    )
  return issues


def validate_annual_report_completeness(
  *,
  report: ArsredovisningData,
  profile: AnnualReportProfile,
  disclosures: AnnualReportDisclosureState,
  eligibility: AnnualReportEligibilityResult,
  stage: AnnualReportValidationStage,
  today_iso: str | None = None,
  share_register: ShareCapitalReconciliation | None = None,
) -> AnnualReportValidationResult:
  """`share_register`: the aktiebok against the settings the aktiekapital note prints; None when the form keeps no aktiebok."""
  today = _parse_iso_date(today_iso if today_iso is not None else today_iso_stockholm())
  period_end = _parse_iso_date(report["fiscal_period"]["period_end"])

  issues: Issues = [
    *eligibility["issues"],
    *_company_issues(report, profile, _parse_iso_date(report["fiscal_period"]["period_start"]), period_end),
    *_management_report_issues(report, profile),
    *_open_year_issues(report, stage),
    *validate_statement_integrity(report),
  ]
  balance_sheet = report["balansrakning"]
  if report["previous_period"] and (balance_sheet["total_assets_previous"] is None or balance_sheet["total_equity_liabilities_previous"] is None):
    issues.append(compliance_issue("AR-COMPARATIVE-MISSING", "error", "statements", "Jämförelsetal saknas trots att ett föregående räkenskapsår finns."))
  if not report["noter"]:
    issues.append(compliance_issue("AR-NOTES-EMPTY", "error", "notes", "Årsredovisningen saknar noter."))
  issues += _share_register_issues(share_register)
  issues += _confirmation_issues(disclosures)
  if report["accounting_framework"] == "k3":
    issues += _k3_issues(report)
  issues += cash_flow_omission_issues(report.get("kassaflodesanalys_omission"))
  if stage != "draft":
    issues += _signer_issues(report, profile)
  if stage == "filing":
    issues += _filing_issues(report, profile, disclosures, period_end, today)
  issues += [compliance_issue("AR-SOURCE-WARNING", "warning", "statements", warning) for warning in report["warnings"]]
  issues += [compliance_issue("AR-SOURCE-ERROR", "error", "notes", error) for error in report.get("errors") or []]

  error_count = sum(issue["severity"] == "error" for issue in issues)
  return {
    "stage": stage,
    "ok": error_count == 0,
    "error_count": error_count,
    "warning_count": sum(issue["severity"] == "warning" for issue in issues),
    "issues": issues,
  }
