"""Input model for the iXBRL årsredovisning generator (src/lib/bokslut/ixbrl/types.ts).

A separate shape from ArsredovisningData (the PDF model) because iXBRL needs concept-keyed amounts for BOTH years (jämförelsesiffror
are mandatory: kontrollera codes 3006/3007), while the PDF model carries label-based lines. The mapper (k2_mapper.py) produces the
concept-keyed parts from trial balances; build_input.py assembles the rest from the same sources the PDF uses.

Amounts are whole SEK, oriented to the concept's natural balance: credit-balance concepts are positive when credit, debit-balance
concepts positive when debit; negative deviates from the natural sign (`sign="-"`). A locked version holds this as JSON, its amounts
as numbers and its statements (rr, br, totals) as objects: read_statements gives them back as the mapper's records."""

from collections.abc import Mapping
from dataclasses import dataclass, fields
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict

from api.annual_report.ixbrl.k2_mapper import ConceptAmount, ConceptAmounts, StatementTotals
from api.annual_report.types import DepreciationPrinciple, FixedAssetNoteTable
from api.money import Number


class IxbrlPeriod(TypedDict):
  start: str
  end: str


class IxbrlCompany(TypedDict):
  name: str
  # As stored in the company settings ("5569999997" or "556999-9997"): the generator writes it as NNNNNN-NNNN everywhere.
  org_number: str
  # Säte (never the postal town): tagged ForetagetsSate on the cover and used as ort in underskrifter.
  registered_office: str | None


class FlerarsRow(TypedDict):
  # Label for the column, e.g. "2025".
  year: str
  nettoomsattning: Number
  resultat_efter_finansiella_poster: Number
  # Percent with one decimal, e.g. 35.5; None when not computable.
  soliditet_pct: Number | None


class Resultatdisposition(TypedDict):
  # Balanserat resultat ONLY (2090-2096 + 2098): must stay value-identical to the BalanseratResultat fact in BR/eget kapital (TA
  # §2.7.3).
  balanserat_resultat: Number
  # Fri överkursfond (2097), shown as its own row tagged Overkursfond.
  overkursfond: Number
  arets_resultat: Number
  summa: Number
  utdelning: Number
  balanseras_i_ny_rakning: Number
  # Styrelsens kommentar (free text from the narrative editor).
  kommentar: str | None


# K3


class K3EquityPost(TypedDict):
  """One equity post of the specification of changes in equity (ÅRL 6 kap. 2 § andra stycket, K3 6.3 a-e), whole SEK,
  credit-positive: an increase of the post is > 0."""

  # The post's balance sheet concept.
  concept: str
  label: str
  bound: bool
  opening: Number
  closing: Number
  # Movement kind (the equity specification's keys) to amount.
  movements: dict[str, Number]


class K3EquityKind(TypedDict):
  kind: str
  label: str


class K3EquityInput(TypedDict):
  # 'ledger': the year's real equity movements (the equity specification built from the 20xx verifikat). 'closing_balances':
  # derived from the balances when no specification exists; preflight refuses to file it.
  source: Literal["ledger", "closing_balances"]
  # Movement kinds in presentation order, with their row labels.
  kinds: list[K3EquityKind]
  posts: list[K3EquityPost]
  # Where the årsredovisning shows it (K3 3.10 allows both): in the förvaltningsberättelse (the year only) or as a statement of its
  # own after the kassaflödesanalys (with the jämförelseår in `previous`).
  placement: Literal["management_report", "separate_statement"]
  # The jämförelseår's posts, when the specification could read that year.
  previous: list[K3EquityPost] | None


type K3CashFlowSection = Literal["lopande", "investering", "finansiering", "likvida_medel"]


class K3CashFlowRow(TypedDict):
  """A kassaflödesanalys row (K3 chapter 7 layout), signed cash effect in whole SEK."""

  key: str
  section: K3CashFlowSection
  label: str
  # fcf concept, or None for a row the taxonomy has none for (untagged).
  concept: str | None
  kind: Literal["line", "subtotal", "total"]
  current: Number
  previous: Number | None
  always_show: bool
  # LikvidaMedel is an instant concept: the balance at the year's start or end.
  instant: NotRequired[Literal["start", "end"]]


class K3CashFlowInput(TypedDict):
  # 'chapter7': the K3 chapter 7 statement (gross investing and financing flows, interest and dividends apart). 'summary': the older
  # summary report; preflight refuses to file it.
  source: Literal["chapter7", "summary"]
  rows: list[K3CashFlowRow]
  # The statement's own reconciliation of årets kassaflöde to likvida medel.
  reconciled: bool


class K3ForvaltningsberattelseText(TypedDict):
  concept: str | None
  heading: str
  text: str


type BalanceSheetSource = Literal["k3_presentation", "k2_mapping"]


class K3IxbrlInput(TypedDict):
  # Förvaltningsberättelse texts beyond verksamheten and väsentliga händelser, by fdr concept.
  forvaltningsberattelse: list[K3ForvaltningsberattelseText]
  equity: K3EquityInput
  # None when the kassaflödesanalys is left out (mindre företag, ÅRL 2 kap. 1 §).
  cash_flow: K3CashFlowInput | None
  # Where the K3 balance sheet posts came from: 'k3_presentation' carries K3's own posts.
  balance_sheet_source: BalanceSheetSource


# The document's parts


class IxbrlForvaltningsberattelse(TypedDict):
  allmant_om_verksamheten: str
  vasentliga_handelser: str
  flerarsoversikt: list[FlerarsRow]
  # Period ranges aligned 1:1 with the flerarsoversikt rows (newest first). Index 0/1 reuse period0/period1; 2/3 get their own
  # contexts.
  flerars_perioder: list[IxbrlPeriod]
  # The year states the flerårsöversikt's amounts in thousands of kronor. The rows above stay whole kronor: the document rounds and
  # tags them at scale 3. Present only when true, so every other input keeps its content hash.
  flerarsoversikt_tkr: NotRequired[bool]
  # equity_specification.EgetKapitalForandring as plain data (k2_equity_table_input).
  eget_kapital: dict[str, Any]
  # The year's changes in equity per post and kind of movement (the report's equity specification, as the PDF prints it): the K2
  # document prints it as one table with every figure tagged. The collapsed table from `eget_kapital` stays for an input without
  # it, with nothing in it, or with a post the document's taxonomy does not hold. The K3 document reads its own copy in `k3.equity`.
  eget_kapital_specifikation: NotRequired[K3EquityInput]
  resultatdisposition: Resultatdisposition
  # The PDF's "Kontrollbalansräkning har upprättats ..." statement (ABL 25 kap.).
  kontrollbalansrakning_upprattad: NotRequired[bool]


class IxbrlNote(TypedDict):
  number: int
  title: str
  body: str
  # The K2 note on anläggningstillgångar as tables per balance sheet post: the document tags the figures from these instead of
  # printing the body. Absent on every other note.
  fixed_assets: NotRequired[list[FixedAssetNoteTable]]
  # The rows of the K2 "Avskrivningar" note per balance sheet post: the document tags each as a tuple of its post's table of
  # avskrivningsprinciper. Absent on every other note.
  depreciation_principles: NotRequired[list[DepreciationPrinciple]]


class IxbrlShareCapital(TypedDict):
  aktiekapital: Number
  antal_aktier: Number


class IxbrlDisclosures(TypedDict):
  long_term_debt_over_five_years: Number
  securities_pledged: str
  contingent_liabilities: str
  parent_company: str | None
  # Registered share capital behind the Aktiekapital note (ÅRL 5 kap. 14 §), so its amount can be tagged. Present when that note is.
  aktiekapital_not: NotRequired[IxbrlShareCapital | None]


class IxbrlMedelantal(TypedDict):
  """Medelantal anställda (FTE) for the current and the previous year."""

  current: Number
  previous: Number | None


class IxbrlSigner(TypedDict):
  first_name: str
  last_name: str
  # Visible role label, e.g. "Styrelseledamot", "Verkställande direktör".
  role: str | None
  # ISO date for UndertecknandeDatum (per signer, TA §2.9.1). None when the request has not been signed yet: the date fact is then
  # omitted (never fabricated) and preflight 1214 blocks filing.
  signed_date: str | None


class IxbrlUnderskrifter(TypedDict):
  ort: str
  # Datering av årsredovisning (the day the board fixed the content): the earliest signature date (datering.py). Tagged only for
  # fiscal years beginning 2024-07-01 or later (element list note on UndertecknandeArsredovisningDatum).
  dateringsdatum: str | None
  signers: list[IxbrlSigner]
  # True when a VD is among the signers: drives FinansiellRapportList.
  har_vd: bool


class IxbrlFaststallelseintyg(TypedDict):
  # AGM date: must be after räkenskapsårets sista dag (kontrollera 1101). None when none is recorded: the document renders a visible
  # placeholder instead of a fabricated date and preflight 1103 blocks filing.
  arsstamma_datum: str | None
  resultatdisposition_outcome: Literal["proposal_approved", "alternative_decision"] | None
  resultatdisposition_decision: str | None
  # The företrädare who will sign at Bolagsverket.
  signer_first_name: str
  signer_last_name: str
  # Roster role ("Styrelseordförande", "VD", ...); written into the document in the taxonomy's vocabulary by certificate_role().
  signer_role: str
  # Document generation date: Bolagsverket overwrites it at the actual signing (TA §4.4: set today's date).
  genererat_datum: str


class IxbrlProgramvara(TypedDict):
  """TA §4.3 head metadata. Name standard "<leverantör> - <produkt>"."""

  namn: str
  version: str


class IxbrlArsredovisningInput(TypedDict):
  company: IxbrlCompany
  period: IxbrlPeriod
  previous_period: IxbrlPeriod | None
  # True when this is the company's first fiscal year: jämförelsesiffror may then legitimately be absent (3006/3007 exemption).
  is_first_fiscal_year: bool
  # RR and BR concept-keyed amounts (risbs posts), and the subtotals and totals from the mapper.
  rr: ConceptAmounts
  br: ConceptAmounts
  totals: StatementTotals
  # The year has no closing entry yet: Årets resultat in the balance sheet is derived from the income statement, so the statements tie
  # although the result is not booked. The preflight refuses it for filing (ACC-2099). Absent for a closed year.
  year_not_closed: NotRequired[Literal[True]]
  forvaltningsberattelse: IxbrlForvaltningsberattelse
  noter: list[IxbrlNote]
  disclosures: IxbrlDisclosures
  medelantal_anstallda: IxbrlMedelantal
  underskrifter: IxbrlUnderskrifter
  # The revisor's hänvisning to the revisionsberättelse (ABL 9 kap. 28 §) as revisorspateckning.py builds it, read live from the
  # roster's revisor slots and the profile. None or absent when none is required and no revisor is in the roster.
  revisorspateckning: NotRequired[dict[str, Any] | None]
  # What only the K3 document carries. Present exactly when entry_point_id is a K3 entry point.
  k3: NotRequired[K3IxbrlInput]
  faststallelseintyg: IxbrlFaststallelseintyg
  programvara: IxbrlProgramvara
  # Resolved via get_entry_point (the taxonomy version is data).
  entry_point_id: str
  # Non-blocking issues collected while building (unmapped accounts etc.).
  warnings: list[str]


@dataclass(frozen=True)
class IxbrlStatementRecords:
  rr: ConceptAmounts
  br: ConceptAmounts
  totals: StatementTotals


def _amount(value: ConceptAmount | Mapping[str, Any]) -> ConceptAmount:
  if isinstance(value, ConceptAmount):
    return value
  previous = value["previous"]
  return ConceptAmount(Decimal(str(value["current"])), None if previous is None else Decimal(str(previous)))


def read_statements(ixbrl: Mapping[str, Any]) -> IxbrlStatementRecords:
  """The statements of an input, live or from a locked version's JSON."""
  totals = ixbrl["totals"]
  return IxbrlStatementRecords(
    rr={concept: _amount(amount) for concept, amount in ixbrl["rr"].items()},
    br={concept: _amount(amount) for concept, amount in ixbrl["br"].items()},
    totals=totals if isinstance(totals, StatementTotals) else StatementTotals(**{each.name: _amount(totals[each.name]) for each in fields(StatementTotals)}),
  )
