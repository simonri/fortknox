"""Shapes of the årsredovisning report as its JSON carries them (src/lib/bokslut/arsredovisning/types.ts). The
kassaflödesanalys is the plain mapping its generator (api.reports) returns."""

from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict

from api.annual_report.equity_kinds import EquityMovementKind
from api.annual_report.workflow_schemas import AuditorOpinion
from api.money import Number

if TYPE_CHECKING:
  # These read this module's shapes.
  from api.annual_report.disclosures.types import DisclosureAnswers, DisclosureEvaluation, K3FirstYearStatus
  from api.annual_report.register_disclosures import RegisterDisclosureTexts


class DepreciationPrinciple(TypedDict):
  """One row of the "Avskrivningar" note: a kind of asset and the period it is depreciated over."""

  # What the row is called ("Inventarier").
  label: str
  # The nyttjandeperiod as printed ("5 år", "3-5 år").
  period: str
  # The balance sheet post the assets are booked on (K2 concept), which names the taxonomy's table the row is tagged
  # as. None when no post covers the assets' account.
  post: str | None


class FixedAssetNoteRow(TypedDict):
  # `block.row`, stable: the iXBRL concept is resolved from it.
  key: str
  label: str
  # Kronor, positive in the direction the taxonomy's standard label names.
  amount: Number
  # What a positive amount does to the block's balance: 1 raises it, -1 lowers it.
  effect: Literal[1, -1]
  kind: Literal["opening", "movement", "closing"]


class FixedAssetNoteBlock(TypedDict):
  key: Literal["cost", "depreciation", "impairment"]
  # Accumulated avskrivningar and nedskrivningar reduce the redovisat värde: their figures print with the opposite sign.
  contra: bool
  rows: list[FixedAssetNoteRow]


class FixedAssetNoteTable(TypedDict):
  """One table of the K2 note on anläggningstillgångar (k2_fixed_asset_note.py)."""

  # The balance sheet post (K2 concept); None when the asset's account is in no post.
  post: str | None
  label: str
  blocks: list[FixedAssetNoteBlock]
  # Utgående redovisat värde: anskaffningsvärden less avskrivningar and nedskrivningar.
  carrying: Number


class NoteEntry(TypedDict):
  # Note number per K2 convention (1 = redovisningsprinciper).
  number: int
  title: str
  # Supports newlines.
  body: str
  # Stable key on notes whose text the user may replace.
  key: NotRequired[str]
  # The generated text, present only when the user replaced the body.
  generated_body: NotRequired[str]
  # The rows of the K2 "Avskrivningar" note per balance sheet post, which the iXBRL document tags; the body carries
  # them as text. Absent on every other note and on versions locked before it existed.
  depreciationPrinciples: NotRequired[list[DepreciationPrinciple]]
  # The K2 note on anläggningstillgångar as tables per balance sheet post.
  fixedAssets: NotRequired[list[FixedAssetNoteTable]]


class K3ForvaltningsberattelseItem(TypedDict):
  """A förvaltningsberättelse text the K3 disclosure matrix adds, with the K3 taxonomy (fdr) concept it is tagged with in
  iXBRL."""

  concept: str | None
  heading: str
  text: str


class FlerarsoversiktRow(TypedDict):
  # Fiscal-year name (e.g. "2025").
  year: str
  net_revenue: Number
  result_after_financial: Number
  # Soliditet = eget kapital / totala tillgångar, in percent.
  soliditet_pct: Number | None


class EgenKapitalRow(TypedDict):
  label: str
  # Positive = credit balance (typical for equity).
  amount: Number


type CashFlowOmissionRule = Literal["allowed", "requires_confirmation", "forbidden"]


class CashFlowOmissionState(TypedDict):
  # What the product may do for this company and year.
  rule: CashFlowOmissionRule
  # The user asked to leave the statement out (persisted choice).
  requested: bool
  # The user confirmed the company is not a större företag.
  confirmed: bool
  # Final outcome: the statement is left out of this document.
  omitted: bool
  # K3 mindre företag: left out by the product whatever the choice, until the statement meets K3 kapitel 7 (model.py
  # apply_cash_flow_omission).
  withheld: NotRequired[bool]
  # The form always carries the statement whatever its size (a bostadsrättsförening, ÅRL 2 kap. 1 §): never withheld, never
  # omitted.
  required_by_form: NotRequired[bool]


class StatementRow(TypedDict):
  """One presentation row of the RR/BR in ÅRL uppställningsform. Post-level only: labels must never contain BAS account
  numbers (Bolagsverket rejects balans-/resultaträkningar med kontonummer)."""

  label: str
  # Stable integrity key for rows whose legal meaning must not depend on the localized presentation label.
  semantic_key: NotRequired[
    Literal[
      "income_statement_result",
      "balance_sheet_current_year_result",
      "balance_sheet_forlagsinsatser",
      "balance_sheet_share_capital",
      "balance_sheet_equity_total",
    ]
  ]
  # Whole-SEK amount for the current year; None on heading rows.
  current: Number | None
  # Previous-year amount (jämförelseår, ÅRL 3:5 §); None on heading rows and when there is no previous fiscal year.
  previous: Number | None
  # Subtotal/total rows render bold with a top border.
  is_total: NotRequired[bool]
  # Section headings carry no amounts.
  is_heading: NotRequired[bool]
  # Indent depth (0 = section, 1 = subsection, 2 = post under subsection).
  indent: NotRequired[int]


class MemberDisclosures(TypedDict):
  """ÅRL 6 kap. 3 §: an ekonomisk förening's förvaltningsberättelse must state (1) material changes in the number of
  members, (2) the sum of insatser to be repaid during the next fiscal year under EFL 10 kap. 11 and 16 §§, (3) the right
  to distribution that förlagsinsatser carry, and (4) the sum of förlagsinsatser given notice for redemption in the next
  two fiscal years. None means unanswered, never "inga": a missing answer blocks filing; an entered 0 prints "inga"."""

  member_count_change: str | None
  insatser_repayable_next_year: Number | None
  forlagsinsatser_dividend_right: str | None
  forlagsinsatser_redeemable_two_years: Number | None


class EquityPostYear(TypedDict):
  concept: str
  label: str
  bound: bool
  opening: Number
  # Non-zero movements only, credit-positive.
  movements: dict[EquityMovementKind, Number]
  closing: Number


class EquityYearTotals(TypedDict):
  opening: Number
  movements: dict[EquityMovementKind, Number]
  closing: Number


class EquitySpecificationYear(TypedDict):
  """equity-specification.ts EquitySpecificationYear."""

  fiscal_period_id: str
  name: str
  period_start: str
  period_end: str
  posts: list[EquityPostYear]
  totals: EquityYearTotals
  # The year's result or an omföring was derived (the year was never closed in these books).
  derived: bool
  # Verifikat in 'ovrigt': the user should classify them.
  unclassified: list[dict[str, Any]]
  # Verifikat the user classified (the overrides), so the choice can be seen and changed. Absent when there are none.
  user_classified: NotRequired[list[dict[str, Any]]]


class EquitySpecification(TypedDict):
  """equity-specification.ts EquitySpecification."""

  # Where the årsredovisning prints it (K3 3.10 allows both; default förvaltningsberättelsen).
  placement: Literal["management_report", "separate_statement"]
  current: EquitySpecificationYear
  # The jämförelseår, when its trial balance and verifikat could be read.
  previous: EquitySpecificationYear | None
  # Kinds with a movement in either year, in presentation order.
  kinds: list[EquityMovementKind]
  # 'k2' on a report that prints the K2 taxonomy's row labels. Absent on a K3 report, and on a K2 report built before
  # those labels existed: a locked version keeps the row labels it was signed with.
  row_labels: NotRequired[Literal["k2"]]
  warnings: list[str]
  # Where the books and the balance sheet disagree (empty when they tie).
  integrity_issues: list[str]


class ReportCompany(TypedDict):
  name: str
  org_number: str
  entity_type: str
  # Företagets säte: the municipality the company is registered in (never the postal town). None when none is stored;
  # completeness then refuses to finalise the report.
  registered_office: str | None


class ReportPeriod(TypedDict):
  id: str
  name: str
  period_start: str
  period_end: str


class ResultatdispositionAmounts(TypedDict):
  retained_earnings: Number
  share_premium_reserve: Number
  # Derived from the statutory statement mapping, never narrative input.
  current_year_result: Number
  total: Number
  proposed_dividend: Number
  carried_forward: Number


class Forvaltningsberattelse(TypedDict):
  description: str
  important_events: str
  kontrollbalans_required: bool
  flerarsoversikt: list[FlerarsoversiktRow]
  # The year states the flerårsöversikt's amounts in thousands of kronor. The rows above stay whole kronor. Present only
  # when true, so the content hash of every other report is unchanged.
  flerarsoversikt_tkr: NotRequired[bool]
  # The equity posts at year end (kept for versions saved before the specification).
  egen_kapital_changes: list[EgenKapitalRow]
  # Styrelsens förslag till resultatdisposition.
  resultatdisposition: str
  proposed_dividend: Number
  resultatdisposition_amounts: ResultatdispositionAmounts
  # ISO date of the årsstämma (or föreningsstämma) where the årsredovisning was adopted; None: not yet recorded.
  agm_date: str | None
  # None for every form but an ekonomisk förening.
  member_disclosures: NotRequired[MemberDisclosures | None]
  # What the AGM actually decided, distinct from the board's proposal.
  agm_disposition_outcome: Literal["proposal_approved", "alternative_decision"] | None
  agm_disposition_decision: str | None


class Balansrakning(TypedDict):
  assets: list[StatementRow]
  total_assets: Number
  # Jämförelseår total; None when previous_period is None.
  total_assets_previous: Number | None
  equity_liabilities: list[StatementRow]
  total_equity_liabilities: Number
  total_equity_liabilities_previous: Number | None


class EquityChangesStatement(TypedDict):
  rows: list[EgenKapitalRow]
  closing_total: Number


class PendingCloseResult(TypedDict):
  result: Number
  carried_in: Number


class ReportSignature(TypedDict):
  role: str
  name: str
  signed_at: str | None


class AuditorPateckning(TypedDict):
  required: bool
  firm_name: str | None
  opinion: AuditorOpinion | None


class DisclosureConfirmations(TypedDict):
  long_term_debt_over_five_years: bool
  securities_pledged: bool
  contingent_liabilities: bool
  parent_company: bool


class ReportDisclosures(TypedDict):
  """The manual disclosure overrides persisted on arsredovisning_narratives. None means the generated text."""

  long_term_debt_over_five_years: Number | None
  securities_pledged: str | None
  contingent_liabilities: str | None
  parent_company_name: str | None
  parent_company_org_number: str | None
  parent_company_city: str | None
  # What the registers in Avtal och åtaganden say on the balance date; the fields above override them when filled in. Absent
  # when no register has anything, so the content hash of every other report is unchanged.
  from_registers: NotRequired["RegisterDisclosureTexts"]
  # ÅRL 5:20 §: manual medelantal anställda. None: computed from the employees; the note and the iXBRL fact reflect whichever won.
  medelantal_anstallda_override: int | None
  # ÅRL 6 kap. 3 § inputs, ekonomisk förening only: absent for other forms so their content hash is untouched.
  member_count_change: NotRequired[str | None]
  insatser_repayable_next_year: NotRequired[Number | None]
  forlagsinsatser_dividend_right: NotRequired[str | None]
  forlagsinsatser_redeemable_two_years: NotRequired[Number | None]
  # The choice to leave the K3 kassaflödesanalys out, and the confirmation that the company is not a större företag. Only
  # honoured when the law permits (cash_flow_omission.py).
  omit_kassaflodesanalys: bool
  kassaflodesanalys_omission_confirmed: bool
  # K3 only: the answers to the disclosure matrix, by requirement id.
  disclosure_answers: NotRequired["DisclosureAnswers"]
  # K3 only: the user's classification of equity verifikat the ledger cannot classify (journal entry id to kind, K3 6.3).
  equity_movement_overrides: NotRequired[dict[str, EquityMovementKind]]
  # K3 only: print the specification of changes in equity as a statement of its own.
  equity_statement_separate: NotRequired[bool]
  confirmations: DisclosureConfirmations


class ArsredovisningData(TypedDict):
  """The structured data of an årsredovisning, generated from the income statement, the balance sheet, the asset register
  and the salary data; the PDFs and the in-app preview read it."""

  company: ReportCompany
  fiscal_period: ReportPeriod
  # The previous fiscal period backing the jämförelseår column (ÅRL 3:5 §). None for the company's first fiscal year, or
  # when the previous year's trial balance could not be generated (a warning is emitted then).
  previous_period: ReportPeriod | None
  # Which BFNAR framework the document was generated under.
  accounting_framework: Literal["k2", "k3"]
  # The year has no closing entry yet, so its result still sits on the result accounts. Absent for a closed year.
  result_pending_close: NotRequired[PendingCloseResult]
  forvaltningsberattelse: Forvaltningsberattelse
  resultatrakning: list[StatementRow]
  balansrakning: Balansrakning
  noter: list[NoteEntry]
  # K3 only: the kassaflödesanalys (indirect method), the generator's report without its fiscal_period_id.
  kassaflodesanalys: NotRequired[dict[str, Any]]
  # K3 only: the choice to leave the kassaflödesanalys out and whether the law lets this company do so.
  kassaflodesanalys_omission: NotRequired[CashFlowOmissionState]
  # The specification of changes in equity (ÅRL 6 kap. 2 § andra stycket, K3 6.3). Absent only on versions saved before
  # it existed.
  equity_specification: NotRequired[EquitySpecification]
  # Versions saved before the specification: the K3 statement derived from closing balances. No longer produced; the PDF
  # still renders a stored one.
  equity_changes_statement: NotRequired[EquityChangesStatement]
  # K3 only: the förvaltningsberättelse texts the disclosure matrix adds, in document order.
  k3_forvaltningsberattelse: NotRequired[list[K3ForvaltningsberattelseItem]]
  # K3 only: the disclosure matrix evaluated for this report.
  k3_disclosures: NotRequired["list[DisclosureEvaluation]"]
  # K3 only: whether the document is a granskningsutkast or released. Absent on versions saved before the release flag: a
  # granskningsutkast.
  k3_release: NotRequired[Literal["review_draft", "final"]]
  # K3 only: whether this is the company's first K3 year (K3 35.3).
  k3_first_year: NotRequired["K3FirstYearStatus"]
  # Board members and VD, and the revisor's slots (revisor roles, the revisorspåteckning).
  signatures: list[ReportSignature]
  # The profile's revisorspåteckning facts, read live when a file is rendered. Absent on versions and drafts made before
  # the revisor package.
  auditor_pateckning: NotRequired[AuditorPateckning | None]
  # Pre-download warnings the UI surfaces so the user knows the PDF is not yet Bolagsverket-fileable as-is.
  warnings: list[str]
  # Faults the build found that make the document wrong as filed: each blocks the lock. Absent when there is none.
  errors: NotRequired[list[str]]
  # The manual disclosure overrides persisted on arsredovisning_narratives.
  disclosures: ReportDisclosures
