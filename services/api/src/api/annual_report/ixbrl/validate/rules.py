"""Pre-flight validation of an iXBRL årsredovisning: a local mirror of Bolagsverket's `kontrollera` service (GUIDE.md Appendix E
codes) (src/lib/bokslut/ixbrl/validate/rules.ts).

Runs on the assembled IxbrlArsredovisningInput before generation and upload, so the wizard can surface actionable issues without an
API round-trip and installs without Bolagsverket credentials still get the checks. An 'error' means Bolagsverket would reject the
document or a föreläggande is near-certain: the wizard blocks Skicka in. A 'warn' is a kontrollera warn-level utfall: filing is
allowed (GUIDE §4.2.2) but the user should review."""

from collections.abc import Iterator, Mapping
from typing import Any, TypedDict

from api.annual_report.ixbrl.revisorspateckning import pateckning_datum
from api.annual_report.ixbrl.types import IxbrlStatementRecords, read_statements
from api.annual_report.ixbrl.validate.issues import PreflightIssue, error, warn
from api.annual_report.ixbrl.validate.k3_rules import run_k3_preflight_checks
from api.bookkeeping.validate_period_duration import exceeds_fiscal_year_cap
from api.common.dates import add_days_iso, has_ended, today_iso_stockholm
from api.common.invariants.org_number import has_invalid_org_number_check_digit, is_org_number_shaped
from api.common.js_error import js_str
from api.common.zod import js_trim

type IxbrlInput = Mapping[str, Any]


class PreflightResult(TypedDict):
  issues: list[PreflightIssue]
  errors: list[PreflightIssue]
  warnings: list[PreflightIssue]
  ok: bool


def _missing_comparatives(code: str, statement: str, input_: IxbrlInput) -> PreflightIssue:
  """A year that is not the company's first has no comparison figures: the year before it is not on record, or it did not load. The
  refusal names the year and the only ways to record it. A year in a hole wider than the 18 months one year may run cannot go through
  the create door, which demands that a gap fill ends the day before the next year, so a SIE file or a bank row dated in that year is
  what is left."""
  return error(
    code,
    f"Jämförelsesiffror saknas i {statement}. De krävs eftersom det här inte är företagets första räkenskapsår, "
    + f"och räkenskapsåret som slutar {add_days_iso(input_['period']['start'], -1)} finns inte i bokföringen eller gick inte att läsa. "
    + "Lägg in året genom att importera en SIE-fil för det eller bokföra en bankrad daterad i det. "
    + "Saknas högst 18 månader kan du också lägga till det under Inställningar → Bokföring → Räkenskapsår.",
  )


def _org_number(raw: str) -> Iterator[PreflightIssue]:
  """The shared rule (api.common.invariants.org_number), so this agrees with the AGI and SRU exports about what a valid org number is."""
  org_number = js_trim(raw)
  if not is_org_number_shaped(org_number):
    yield error("1035", f'Organisationsnumret "{raw}" är inte giltigt (förväntat format NNNNNN-NNNN).')
  elif has_invalid_org_number_check_digit(org_number):
    # A warning on purpose: whether every org number Bolagsverket accepts satisfies Luhn is not verified against a primary source, and
    # an error would block a statutory filing on that assumption.
    yield warn("1035", f'Organisationsnumret "{raw}" har fel kontrollsiffra. Kontrollera sista siffran.')


def _completeness(input_: IxbrlInput, statements: IxbrlStatementRecords) -> Iterator[PreflightIssue]:
  if not js_trim(input_["company"]["name"]):
    yield error("1020", "Företagsnamnet saknas i årsredovisningen.")
  yield from _org_number(input_["company"]["org_number"])
  if not js_trim(input_["forvaltningsberattelse"]["allmant_om_verksamheten"]):
    yield error("1051", "Förvaltningsberättelsen saknas (Allmänt om verksamheten är tom).")
  if statements.totals.arets_resultat.current == 0 and all(amount.current == 0 for amount in statements.rr.values()):
    yield warn("1060", "Resultaträkningen verkar sakna belopp: kontrollera att räkenskapsåret innehåller bokförda transaktioner.")
  if statements.totals.tillgangar.current == 0:
    yield warn("1064", "Balansräkningen verkar sakna belopp (Summa tillgångar är 0).")

  signers = input_["underskrifter"]["signers"]
  if not signers:
    yield error("1107", "Underskrifter saknas: årsredovisningen måste skrivas under av styrelsen (och ev. VD).")
  if any(not js_trim(signer["first_name"]) or not js_trim(signer["last_name"]) for signer in signers):
    yield error("1201", "Det saknas för- eller efternamn på den eller de som skrivit under årsredovisningen.")
  if any(not signer["signed_date"] for signer in signers):
    yield error("1214", "Datum för underskrifter saknas: alla underskrifter måste ha ett datum.")

  intyg = input_["faststallelseintyg"]
  if not js_trim(intyg["signer_first_name"]) or not js_trim(intyg["signer_last_name"]):
    yield error("1169", "Namnförtydligandet saknas i fastställelseintyget (välj undertecknare).")
  if not intyg["arsstamma_datum"]:
    yield error("1103", "Datum för årsstämman saknas i fastställelseintyget.")
  if not intyg["resultatdisposition_outcome"]:
    yield error("ACC-AGM-DISP", "Årsstämmans beslut om resultatdisposition saknas.")
  if intyg["resultatdisposition_outcome"] == "alternative_decision" and not js_trim(intyg["resultatdisposition_decision"] or ""):
    yield error("ACC-AGM-DISP-TEXT", "Årsstämmans alternativa resultatdisposition saknar beslutstext.")


def _date_order(input_: IxbrlInput, today: str) -> Iterator[PreflightIssue]:
  start, end = input_["period"]["start"], input_["period"]["end"]
  agm = input_["faststallelseintyg"]["arsstamma_datum"]
  signed_dates = [signer["signed_date"] for signer in input_["underskrifter"]["signers"]]
  if not has_ended(end, today):
    yield error("1015", f"Räkenskapsårets sista dag ({end}) har inte passerats ännu.")
  if exceeds_fiscal_year_cap(start, end):
    yield error("1046", f"Räkenskapsåret {start}: {end} är längre än 18 månader.")
  if agm and agm <= end:
    yield error("1101", f"Datum för årsstämman ({agm}) får inte vara tidigare än eller samma som räkenskapsårets sista dag ({end}).")
  if agm and agm > today:
    yield error("1178", f"Datum för årsstämman ({agm}) får inte vara senare än dagens datum: håll årsstämman innan inlämning.")
  if within := next((day for day in signed_dates if day and day <= end), None):
    yield error("1114", f"Datum för underskrift ({within}) får inte vara tidigare än eller samma som räkenskapsårets sista dag ({end}).")
  if agm and (late := next((day for day in signed_dates if day and day > agm), None)):
    yield error("1183", f"Datum för årsstämman ({agm}) är tidigare än styrelsens underskrift ({late}).")
  dated = input_["underskrifter"]["dateringsdatum"]
  earliest = min((day for day in signed_dates if day is not None), default=None)
  if dated and earliest and dated > earliest:
    yield warn("1232", f"Datum för årsredovisningen ({dated}) är senare än styrelsens tidigaste underskrift ({earliest}).")
  if agm and input_["faststallelseintyg"]["genererat_datum"] < agm:
    yield warn(
      "1165",
      "Datum för underskrift av fastställelseintyget sätts till genereringsdagen, som ligger före årsstämman: "
      + "Bolagsverket skriver över datumet vid signering.",
    )


def _balance(input_: IxbrlInput, statements: IxbrlStatementRecords) -> Iterator[PreflightIssue]:
  """Exact comparisons: Bolagsverket compares the tagged totals exactly, and the mapper already absorbs legitimate ±1 kr rounding
  residuals."""
  totals = statements.totals
  assets, equity_and_liabilities = totals.tillgangar.current, totals.eget_kapital_skulder.current
  if assets != equity_and_liabilities:
    yield error(
      "3005",
      f'"Summa tillgångar" ({js_str(assets)} kr) och "Summa eget kapital och skulder" ({js_str(equity_and_liabilities)} kr) stämmer inte överens.',
    )
  if not input_["is_first_fiscal_year"]:
    if totals.tillgangar.previous is None:
      yield _missing_comparatives("3006", "balansräkningen", input_)
    if totals.arets_resultat.previous is None:
      yield _missing_comparatives("3007", "resultaträkningen", input_)

  # A year not closed yet ties only because Årets resultat is derived from the income statement: the result is still not booked.
  if input_.get("year_not_closed"):
    yield error(
      "ACC-2099",
      "Räkenskapsåret är inte avslutat i bokföringen: Årets resultat i balansräkningen är hämtat från resultaträkningen. "
      + "Genomför bokslutet innan inlämning.",
    )
    return
  earned = totals.arets_resultat.current
  booked_post = statements.br.get("AretsResultatEgetKapital")
  booked = booked_post.current if booked_post else 0
  if earned != booked:
    yield error(
      "ACC-2099",
      f"Årets resultat enligt resultaträkningen ({js_str(earned)} kr) stämmer inte med eget kapital-posten Årets resultat "
      + f"({js_str(booked)} kr): kör bokslutet (resultatdisposition) innan inlämning.",
    )


def _revisorspateckning(input_: IxbrlInput) -> Iterator[PreflightIssue]:
  """The revisor's hänvisning to the revisionsberättelse (ABL 9 kap. 28 §). Our own checks, not mirrors of a published kontrollera code."""
  pateckning = input_.get("revisorspateckning")
  if not pateckning:
    return
  revisorer, firm = pateckning["revisorer"], pateckning["revisionsbolag"]
  if pateckning["required"] and not revisorer:
    yield error(
      "ACC-REVISOR-MISSING",
      "Revisionsberättelse krävs men ingen revisor finns bland undertecknarna: "
      + "lägg till revisorn så att revisorspåteckningen kommer med (ABL 9 kap. 28 §).",
    )
  if any(not revisor["signed_date"] for revisor in revisorer):
    yield error("ACC-REVISOR-DATE", "Datum för revisorspåteckningen saknas: registrera revisorns påteckning när revisionsberättelsen har lämnats.")
  if revisorer and pateckning["opinion"] is None:
    yield error(
      "ACC-REVISOR-OPINION",
      "Ange vad revisionsberättelsen innehåller (utan eller med modifierade uttalanden) så att revisorspåteckningen kan märkas rätt.",
    )
  if firm and not any(revisor["huvudansvarig"] for revisor in revisorer):
    yield error("ACC-REVISOR-HUVUDANSVARIG", f"Revisionsbolaget {firm} är valt som revisor men ingen huvudansvarig revisor finns bland undertecknarna.")
  if revisorer and not pateckning["required"]:
    yield warn(
      "ACC-REVISOR-NOT-REQUIRED",
      "Det finns en revisor bland undertecknarna men revisionsberättelse är inte angiven som krävd: kontrollera uppgiften i grunduppgifterna.",
    )

  given = pateckning_datum([revisor["signed_date"] for revisor in revisorer])
  if not given:
    return
  latest_board = max((signer["signed_date"] for signer in input_["underskrifter"]["signers"] if signer["signed_date"]), default=None)
  if latest_board and given < latest_board:
    yield warn("ACC-REVISOR-ORDER", f"Revisorspåteckningen ({given}) är daterad före styrelsens sista underskrift ({latest_board}).")
  agm = input_["faststallelseintyg"]["arsstamma_datum"]
  if agm and given > add_days_iso(agm, -21):
    yield warn("ACC-REVISOR-AGM", f"Revisionsberättelsen ({given}) ska lämnas till styrelsen senast tre veckor före årsstämman ({agm}), ABL 9 kap. 28 §.")


def _resultatdisposition(input_: IxbrlInput) -> Iterator[PreflightIssue]:
  disposition = input_["forvaltningsberattelse"]["resultatdisposition"]
  dividend, carried, total = disposition["utdelning"], disposition["balanseras_i_ny_rakning"], disposition["summa"]
  if abs(dividend + carried - total) > 1:
    yield error("ACC-DISP", f"Resultatdispositionen går inte ihop: utdelning ({js_str(dividend)}) + balanseras ({js_str(carried)}) ≠ summa ({js_str(total)}).")
  if total < 0 and dividend > 0:
    yield error("ACC-UTD", "Utdelning kan inte föreslås när fritt eget kapital är negativt.")


def run_preflight_checks(input_: IxbrlInput, today_iso: str | None = None) -> PreflightResult:
  today = today_iso or today_iso_stockholm()
  statements = read_statements(input_)
  issues = [
    *_completeness(input_, statements),
    *_date_order(input_, today),
    *_balance(input_, statements),
    *_revisorspateckning(input_),
    *_resultatdisposition(input_),
    *run_k3_preflight_checks(input_, statements),
    # What the mapper noticed (unmapped accounts, reclassifications).
    *(warn("ACC-WARN", warning) for warning in input_["warnings"]),
  ]
  errors = [issue for issue in issues if issue["severity"] == "error"]
  return {"issues": issues, "errors": errors, "warnings": [issue for issue in issues if issue["severity"] == "warn"], "ok": not errors}
