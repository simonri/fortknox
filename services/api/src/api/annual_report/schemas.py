"""Request bodies of the årsredovisning workflow writes (src/lib/bokslut/arsredovisning/workflow-schemas.ts): the narrative texts,
the compliance profile answers, freezing a version, and the signer roster. Every door accepts exactly the same body: the v1 and MCP
operations extend these classes with the path ids. The roles and vocabularies are in workflow_schemas.py."""

from datetime import date
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, ConfigDict, Field

from api.annual_report.disclosures.evaluation import DISCLOSURE_REQUIREMENTS
from api.annual_report.equity_kinds import USER_CLASSIFIABLE_KINDS
from api.annual_report.k2_fixed_asset_note import FIXED_ASSET_STATED_ROWS, K2_FIXED_ASSET_NOTE_POSTS, stated_row_issue
from api.annual_report.note_overrides import EDITABLE_NOTE_KEYS, NOTE_OVERRIDE_MAX_LENGTH, normalize_note_overrides
from api.annual_report.parent_company_identifier import PARENT_COMPANY_IDENTIFIER_ERROR, is_valid_parent_company_identifier
from api.annual_report.workflow_schemas import AuditorOpinion, BoardSignerRole, SignerRole
from api.common.api_schemas._shared import literal_or
from api.common.zod import (
  OMIT,
  RefineCtx,
  ZBool,
  ZInt,
  ZMoney,
  ZodModel,
  ZString,
  compile_js_regex,
  enum_record,
  gte,
  iso_datetime,
  js_trim,
  lte,
  max_len,
  min_len,
  refine,
  regex,
  run_checks,
  transform,
  trim,
  uuid,
  zod_refine,
)
from api.money import js_round2, round_ore

# Control characters would corrupt the PDF or mislead its reader; tab, LF and CR stay for line breaks.
_CONTROL_CHARACTERS = compile_js_regex(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]")
_strip_control_characters = transform(lambda text: _CONTROL_CHARACTERS.sub("", text))

# The lengths are the columns' CHECKs, so a text too long for the database is a 400 here.
type _Text100 = Annotated[ZString, max_len(100), _strip_control_characters]
type _Text200 = Annotated[ZString, max_len(200), _strip_control_characters]
type _Text2000 = Annotated[ZString, max_len(2000), _strip_control_characters]
type _Text4000 = Annotated[ZString, max_len(4000), _strip_control_characters]
type _Text8000 = Annotated[ZString, max_len(8000), _strip_control_characters]
type _NoteText = Annotated[ZString, max_len(NOTE_OVERRIDE_MAX_LENGTH), _strip_control_characters]

# Capped at 1 trillion SEK against overflow in the PDF's formatting.
_MAX_AMOUNT = 1_000_000_000_000
type _Amount = Annotated[ZMoney, gte(0), lte(_MAX_AMOUNT)]


def _is_calendar_date(value: str) -> bool:
  try:
    return date.fromisoformat(value).isoformat() == value
  except ValueError:
    return False


type _CalendarDate = Annotated[ZString, regex(r"^\d{4}-\d{2}-\d{2}$"), refine(_is_calendar_date, "Invalid calendar date")]


def _parent_company_identifier(value: Any) -> Any:
  return run_checks(value, max_len(40), refine(is_valid_parent_company_identifier, PARENT_COMPANY_IDENTIFIER_ERROR))


class DisclosureAnswerSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  applies: ZBool | None = None
  text: _Text8000 | None = None
  choice: Annotated[ZString, max_len(64)] | None = None
  confirmed: ZBool = OMIT


type _DisclosureAnswers = Annotated[dict[str, DisclosureAnswerSchema | None], enum_record([requirement.id for requirement in DISCLOSURE_REQUIREMENTS])]
type _NoteOverrides = Annotated[dict[str, _NoteText | None], enum_record(EDITABLE_NOTE_KEYS), AfterValidator(normalize_note_overrides)]
type _EquityKind = Literal[*USER_CLASSIFIABLE_KINDS]  # type: ignore[valid-type]
type _StatedAmount = Annotated[ZMoney, gte(-_MAX_AMOUNT), lte(_MAX_AMOUNT)]
type _StatedRows = Annotated[dict[str, _StatedAmount | None], enum_record(FIXED_ASSET_STATED_ROWS)]


class NarrativeUpdateSchema(ZodModel):
  """Narrative overrides (förvaltningsberättelse, resultatdisposition, the ÅRL 5 kap. disclosure notes, K3 note texts). Only the
  fields sent change; null clears a field back to the generated text."""

  model_config = ConfigDict(extra="forbid")

  description: _Text4000 | None = Field(None, description="Förvaltningsberättelse: allmänt om verksamheten.")
  important_events: _Text4000 | None = Field(None, description="Förvaltningsberättelse: väsentliga händelser under räkenskapsåret.")
  resultatdisposition: _Text2000 | None = Field(None, description="Styrelsens förslag till resultatdisposition, as text.")
  proposed_dividend: Annotated[_Amount, transform(round_ore)] | None = Field(None, description="Föreslagen utdelning in SEK (rounded to öre); null clears it.")
  agm_date: _CalendarDate | None = Field(None, description="Årsstämmans datum, YYYY-MM-DD (fills the fastställelseintyg).")
  # ÅRL 5:13-15 §§ and the koncernförhållanden: null falls back to the generated "Inga.".
  long_term_debt_over_five_years: _Amount | None = Field(None, description="ÅRL 5:13 §: long-term debt falling due after more than five years, SEK.")
  securities_pledged: _Text4000 | None = Field(None, description="ÅRL 5:14 §: ställda säkerheter.")
  contingent_liabilities: _Text4000 | None = Field(None, description="ÅRL 5:15 §: eventualförpliktelser.")
  parent_company_name: _Text200 | None = Field(None, description="Moderföretagets namn (koncernförhållanden).")
  # An empty string clears the override.
  parent_company_org_number: Annotated[ZString, AfterValidator(literal_or(_parent_company_identifier))] | None = Field(
    None, description="Moderföretagets organisationsnummer or foreign registration id; never a personnummer."
  )
  parent_company_city: _Text100 | None = Field(None, description="Moderföretagets säte.")
  medelantal_anstallda_override: Annotated[ZInt, gte(0), lte(100_000)] | None = Field(
    None, description="ÅRL 5:20 §: medelantal anställda as a whole number; null uses the computed average."
  )
  # ÅRL 6 kap. 3 §: stored for every form, rendered and required only for the ekonomisk förening (AR-EF-MEMBER-INFO).
  member_count_change: _Text2000 | None = Field(None, description="ÅRL 6 kap. 3 § (ekonomisk förening): change in the number of members during the year.")
  insatser_repayable_next_year: Annotated[_Amount, transform(js_round2)] | None = Field(
    None, description="ÅRL 6 kap. 3 § (ekonomisk förening): insatser to repay next fiscal year, SEK; 0 when none."
  )
  forlagsinsatser_dividend_right: _Text2000 | None = Field(
    None, description="ÅRL 6 kap. 3 § (ekonomisk förening): the distribution right förlagsinsatser carry."
  )
  forlagsinsatser_redeemable_two_years: Annotated[_Amount, transform(js_round2)] | None = Field(
    None, description="ÅRL 6 kap. 3 § (ekonomisk förening): förlagsinsatser redeemable within two years, SEK; 0 when none."
  )
  long_term_debt_over_five_years_confirmed: ZBool = OMIT
  securities_pledged_confirmed: ZBool = OMIT
  contingent_liabilities_confirmed: ZBool = OMIT
  parent_company_confirmed: ZBool = OMIT
  agm_disposition_outcome: Literal["proposal_approved", "alternative_decision"] | None = Field(
    None, description="What the årsstämma decided about the resultatdisposition."
  )
  agm_disposition_decision: _Text2000 | None = Field(None, description="The årsstämma's alternative decision, required with alternative_decision.")
  # Only text notes are editable, never notes computed from the books: an unknown key is a 400.
  note_overrides: _NoteOverrides = Field(OMIT, description="K3 note texts by note key; the whole object is replaced, blank or null resets a note.")
  # Honoured only when the company is not a större företag (cash_flow_omission.py).
  omit_kassaflodesanalys: ZBool = OMIT
  kassaflodesanalys_omission_confirmed: ZBool = OMIT
  disclosure_answers: _DisclosureAnswers = Field(
    OMIT, description="K3 disclosure answers by requirement id ({applies, text, choice, confirmed}); merged, null removes one."
  )
  equity_movement_overrides: dict[Annotated[ZString, uuid()], _EquityKind | None] = Field(
    OMIT,
    description="Kind of each unclassified equity verifikat by journal_entry_id (rattelse_av_fel, andrad_redovisningsprincip, ...); merged.",
  )
  equity_statement_separate: ZBool = Field(
    OMIT, description="K3: print the specification of changes in equity as its own statement instead of in the förvaltningsberättelse."
  )
  fixed_asset_note_rows: Annotated[dict[str, _StatedRows | None], enum_record(K2_FIXED_ASSET_NOTE_POSTS)] | None = Field(
    None,
    description=(
      "K2 anläggningstillgångar note: the rows neither the anläggningsregister nor the ledger can tell apart, per balance sheet post (for "
      + "example MaskinerAndraTekniskaAnlaggningar) and row, whole SEK, positive as the taxonomy names the row: cost.omrakningsdifferenser "
      + "(raises anskaffningsvärden), depreciation.omrakningsdifferenser (lowers accumulated avskrivningar), and for nedskrivningar booked on "
      + "the post's write-down accounts outside the register: impairment.fusion (taken over, never negative), impairment.forsaljningar (left "
      + "with an asset sold or scrapped, never negative), impairment.omklassificeringar and impairment.omrakningsdifferenser (lower "
      + "accumulated nedskrivningar). Everything else in the note comes from the register, where each asset says how it was acquired "
      + "(acquisition_type). Merged per row: a row sent replaces that row, null removes a row, a post or everything."
    ),
  )
  flerarsoversikt_tkr: ZBool = Field(
    OMIT,
    description=(
      "State the amounts of the flerårsöversikt in thousands of kronor (tkr) instead of whole kronor, in the PDF and the iXBRL document; "
      + "the statements and notes stay in whole kronor."
    ),
  )

  @zod_refine
  def _narrative_rule(self) -> None:
    ctx = RefineCtx()
    if self.agm_disposition_outcome == "alternative_decision" and not js_trim(self.agm_disposition_decision or ""):
      ctx.add("Årsstämmans alternativa beslut måste beskrivas.", ["agm_disposition_decision"])
    # An amount its row cannot carry is refused, never dropped: the note is stated in whole kronor, and a row whose standard label
    # names one direction takes no negative amount.
    for post, rows in (self.fixed_asset_note_rows or {}).items():
      for row, amount in (rows or {}).items():
        issue = stated_row_issue(row, amount) if amount is not None else None
        if issue:
          ctx.add(issue, ["fixed_asset_note_rows", post, row])
    ctx.done()


class ComplianceUpdateSchema(ZodModel):
  """Compliance profile answers: the facts about the company the ÅRL/K2/K3 rules need (publikt bolag, moderföretag,
  revisionsberättelse, ...) and the user's confirmations (narrative, K2 assessment, signer roster)."""

  model_config = ConfigDict(extra="forbid")

  is_public_limited_company: ZBool | None = None
  is_in_liquidation: ZBool | None = None
  securities_traded_on_regulated_market: ZBool | None = None
  is_parent_company: ZBool | None = None
  parent_group_size: Literal["none", "small", "large"] | None = None
  prepares_consolidated_accounts: ZBool | None = None
  has_foreign_branch: ZBool | None = None
  has_crypto_assets: ZBool | None = None
  has_share_based_payments: ZBool | None = None
  has_convertible_debt: ZBool | None = None
  building_revenue_share_pct: Annotated[ZMoney, gte(0), lte(100)] | None = None
  has_material_deferred_tax: ZBool | None = None
  previous_year_framework: Literal["k2", "k3", "none"] | None = Field(
    None, description="K3: the framework of the previous årsredovisning (none: this is the first one)."
  )
  has_other_temporary_differences: ZBool | None = Field(
    None, description="K3: temporary differences other than obeskattade reserver (buildings, underskottsavdrag, ...)."
  )
  reporting_currency: Literal["SEK", "EUR"] = OMIT
  auditor_report_required: ZBool | None = None
  auditor_report_included: ZBool = OMIT
  auditor_firm_name: Annotated[_Text200, transform(lambda name: js_trim(name) or None)] | None = Field(
    None, description="The registered revisionsbolag elected as revisor (ValtRevisionsbolagsnamn); null when a natural person is the revisor."
  )
  auditor_opinion: AuditorOpinion | None = Field(
    None, description="What the revisionsberättelse says, for the revisorspåteckning: unmodified, modified, or the avstyrkt/varken sentence."
  )
  dividend_prudence_confirmed: ZBool | None = None
  narrative_confirmed: ZBool = Field(OMIT, description="The user has reviewed the förvaltningsberättelse texts.")
  k2_assessment_confirmed: ZBool = Field(OMIT, description="The user confirms the K2 eligibility assessment.")
  signer_roster_confirmed: ZBool = Field(OMIT, description="The user confirms the signer roster matches the board and VD registered at Bolagsverket.")

  @zod_refine
  def _at_least_one_field(self) -> None:
    ctx = RefineCtx()
    if not self.model_fields_set:
      ctx.add("At least one field is required")
    ctx.done()


class CertificateSignerSchema(ZodModel):
  """Who may sign the fastställelseintyg: every board role, never the revisor (the intyg is filed with the årsredovisning under
  ÅRL 8 kap. 3 §)."""

  model_config = ConfigDict(extra="forbid")

  first_name: Annotated[ZString, min_len(1), max_len(100)]
  last_name: Annotated[ZString, min_len(1), max_len(100)]
  role: BoardSignerRole


class VersionCreateSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  action: Literal["snapshot", "finalize"] = Field(description="snapshot saves a draft version; finalize freezes the version for signing (ready_for_signature).")
  certificate_signer: CertificateSignerSchema = Field(OMIT, description="Who signs the fastställelseintyg (a board member or the VD).")


# A name is not an identity number: a personnummer must never land in the roster, or in a staged operation's params.
_PERSONNUMMER_SHAPED = compile_js_regex(r"\d{6}[-+]?\d{4}")
_WHITESPACE = compile_js_regex(r"\s")


def _is_not_personnummer(name: str) -> bool:
  return _PERSONNUMMER_SHAPED.search(_WHITESPACE.sub("", name)) is None


class SignatoryCreateSchema(ZodModel):
  role: SignerRole = Field(
    description=(
      "Styrelseledamot, Styrelseordförande, VD or Verkställande direktör for the board; Auktoriserad revisor, Godkänd revisor or "
      + "Huvudansvarig revisor for the revisor, whose slot holds the revisorspåteckning."
    )
  )
  signer_name: Annotated[ZString, trim(), min_len(1), max_len(200), refine(_is_not_personnummer, "Ange namnet, inte personnummer.")] = Field(
    description="Full name as registered at Bolagsverket. Never a personnummer."
  )


class SignatureSignedSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  status: Literal["signed"]
  annual_report_version_id: Annotated[ZString, uuid()] = Field(description="The ready_for_signature version the signature is for.")
  signing_method: Literal["paper_original", "advanced_e_signature", "bankid"]
  evidence_reference: Annotated[ZString, trim(), min_len(1), max_len(128), regex(r"^(archive|document|receipt):[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$")] = Field(
    description="Where the signed original is kept: archive:<ref>, document:<id> or receipt:<ref>."
  )
  signed_at: Annotated[ZString, iso_datetime()] = Field(OMIT, description="ISO timestamp; defaults to now. Not before finalization, not in the future.")


class SignatureDeclinedSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  status: Literal["declined"]


type SignatureTransitionSchema = Annotated[SignatureSignedSchema | SignatureDeclinedSchema, Field(discriminator="status")]
