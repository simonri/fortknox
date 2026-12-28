"""The request contracts of the Bolaget operations (src/lib/operations/bolaget.ts, agent.api.18), ported ahead by
corporate.api.01: the dashboard's doors validate their bodies with them before agent lands (owner values, RULINGS 1;
pinned to the TS by tests/parity/corporate). agent adds the operations themselves and keeps these.

A new party is named by name; a personnummer never travels here: it is entered in the app."""

from typing import Annotated, Literal

from pydantic import Field

from api.common.invariants.zod import SaneIsoDateSchema as SaneIsoDate
from api.common.zod import OMIT, ZBool, ZInt, ZMoney, ZString, gt, gte, lte, max_len, min_len, regex, trim, uuid
from api.corporate.beneficial_owners import BoControlKind
from api.corporate.strict import StrictBody
from api.corporate.types import PartyKind, ShareEventKind, TransferReason

type _Uuid = Annotated[ZString, uuid()]
type _Name = Annotated[ZString, trim(), min_len(1), max_len(200)]
type _OrgNumber = Annotated[ZString, trim(), max_len(20)]


class ShareEventIn(StrictBody):
  kind: ShareEventKind = Field(
    description="bildande, ingaende (a holding carried over from the register the company kept before, as it stood on event_date and with the share"
    + " numbers that register gives; only while the register is set up), nyemission, fondemission, overlatelse, indragning, omvandling, "
    + "split, sammanlaggning, aktiebrev, pant, nyttjanderatt, anteckning or rattelse.",
  )
  event_date: SaneIsoDate | None = Field(
    None,
    description="The day of the event (YYYY-MM-DD); never in the future, today when left out. For ingaende: the day the holding stood; the register"
    + " shows the holding from that day on. Once the register is in use (setup_completed_at set) the entry carries today, and an earlier "
    + "day given here is kept as occurred_on.",
  )
  occurred_on: SaneIsoDate | None = Field(
    None,
    description="The day of the event, when the entry carries a later day. Seldom needed: an earlier event_date becomes this by itself once the "
    + "register is in use.",
  )
  completes_setup: ZBool | None = Field(
    None,
    description="True on the entry that makes the register complete: every share of the company is then entered, the register is taken into use, "
    + "entries carry the day they are made from then on, and no ingaende entry is taken. Cannot be undone. To complete a register that "
    + "needs no further entry, send kind anteckning with completes_setup true and no note: the register writes its own note of the "
    + "completion, and that note is the entry.",
  )
  share_class_code: Annotated[ZString, trim(), max_len(12)] | None = Field(
    None,
    description="The class, e.g. A. Optional when the company has one class; the first issue creates class A.",
  )
  to_share_class_code: Annotated[ZString, trim(), max_len(12)] | None = Field(None, description="omvandling: the class the shares become.")
  from_party_id: _Uuid | None = Field(
    None,
    description="overlatelse, indragning, omvandling: the current holder (party_id from gnubok_get_share_register).",
  )
  to_party_id: _Uuid | None = Field(None, description="Issues and overlatelse: the receiving party, when already in the register.")
  to_name: _Name | None = Field(None, description="Or the receiver's name, for a new holder.")
  to_kind: PartyKind | None = Field(None, description="person (default) or company.")
  to_org_number: _OrgNumber | None = Field(None, description="A company receiver's org number. Never a personnummer.")
  range_start: Annotated[ZInt, gte(1)] | None = Field(None, description="First share number. For ingaende: the number the earlier register gives.")
  range_end: Annotated[ZInt, gte(1)] | None = Field(None, description="Last share number.")
  share_count: Annotated[ZInt, gte(1), lte(1_000_000_000)] | None = Field(
    None,
    description="Instead of a range: issues take the next free numbers, transfers the holder's lowest block that fits. For ingaende only when one "
    + "holder has every share (numbered from 1); otherwise send the range the earlier register gives.",
  )
  transfer_reason: TransferReason | None = Field(None, description="overlatelse: kop, gava, arv, testamente, bodelning, byte, apport or annat.")
  price_total: Annotated[ZMoney, gte(0), lte(1e13)] | None = Field(None, description="Price or subscription amount in SEK, if any.")
  ratio: Annotated[ZInt, gte(2), lte(1_000_000)] | None = Field(
    None,
    description="split: each share becomes ratio; sammanlaggning: ratio shares become one.",
  )
  aktiebrev_number: Annotated[ZString, trim(), max_len(40)] | None = Field(None, description="aktiebrev: its number.")
  aktiebrev_action: Literal["issued", "returned"] | None = Field(None, description="aktiebrev: issued, or returned (makulerat).")
  counterparty_party_id: _Uuid | None = Field(None, description="pant: the pledgee; nyttjanderatt: the holder of the right.")
  counterparty_name: _Name | None = Field(None, description="Or their name, when new.")
  counterparty_kind: PartyKind | None = None
  counterparty_org_number: _OrgNumber | None = None
  note_status: Literal["open", "closed"] | None = Field(None, description="pant, nyttjanderatt: open or end the note.")
  corrects_event_id: _Uuid | None = Field(None, description="rattelse: the entry it voids. Enter the correct entry separately.")
  registered_on: SaneIsoDate | None = Field(None, description="Emissions: the day Bolagsverket registered the decision.")
  decision_id: _Uuid | None = None
  document_id: _Uuid | None = Field(None, description="The underlying document in the archive (avtal, protokoll).")
  note: Annotated[ZString, trim(), max_len(2000)] | None = Field(
    None,
    description="Free text; required for anteckning and rattelse (the reason), except an anteckning that only completes the setup.",
  )
  forbehall_cleared: ZBool | None = Field(None, description="overlatelse: the class's samtycke, förköp or hembud has been handled.")
  to_is_new: ZBool | None = Field(
    None,
    description="to_name is somebody new although a person with that name is already in the registers (otherwise the entry is made for that person,"
    + " and the preview says so).",
  )
  counterparty_is_new: ZBool | None = Field(
    None,
    description="counterparty_name is somebody new although a person with that name is already in the registers.",
  )
  expected_last_event_number: Annotated[ZInt, gte(0)] | None = Field(
    None,
    description="last_event_number from the preview or from gnubok_get_share_register. When the register has a newer entry the write is refused "
    + "with SHARE_REGISTER_STALE instead of landing on a register you have not seen.",
  )


class _Forbehall(StrictBody):
  forbehall_samtycke: ZBool = Field(OMIT, description="Samtyckesförbehåll (ABL 4:8).")
  forbehall_forkop: ZBool = Field(OMIT, description="Förköpsförbehåll (ABL 4:18).")
  forbehall_hembud: ZBool = Field(OMIT, description="Hembudsförbehåll (ABL 4:27).")
  forbehall_omvandling: ZBool = Field(OMIT, description="Omvandlingsförbehåll (ABL 4:6).")
  forbehall_inlosen: ZBool = Field(OMIT, description="Inlösenförbehåll (ABL 20:31).")
  forbehall_text: Annotated[ZString, trim(), max_len(4000)] | None = Field(None, description="The clause as the bolagsordning words it.")
  bolagsordning_reference: Annotated[ZString, trim(), max_len(200)] | None = Field(None, description="Where in the bolagsordning, e.g. § 9.")


class _NewShareClass(StrictBody):
  code: Annotated[ZString, trim(), regex(r"^[A-Za-z0-9]{1,12}$")] = Field(description="Short code, e.g. A, B, Stam, Pref.")
  name: Annotated[ZString, trim(), max_len(100)] | None = None
  votes_per_share: Annotated[ZMoney, gt(0), lte(1_000_000)] = Field(description="Votes per share, e.g. 1 or 10 (or 0.1).")


class ShareClassCreateIn(_Forbehall, _NewShareClass):
  pass


class _ShareClassTerms(StrictBody):
  name: Annotated[ZString, trim(), max_len(100)] | None = None
  votes_per_share: Annotated[ZMoney, gt(0), lte(1_000_000)] = OMIT


class ShareClassPatchBody(_Forbehall, _ShareClassTerms):
  """The class is in the path."""


class _ShareClassId(StrictBody):
  share_class_id: _Uuid = Field(description="The class (share_class_id).")


class ShareClassUpdateIn(ShareClassPatchBody, _ShareClassId):
  pass


# COMPANY_ROLE_KINDS without verklig_huvudman, which an assessment records.
type AssignableRoleKind = Literal[
  "styrelseledamot",
  "styrelseordforande",
  "styrelsesuppleant",
  "vd",
  "vice_vd",
  "sarskild_firmatecknare",
  "revisor",
  "huvudansvarig_revisor",
  "revisorssuppleant",
  "kontaktperson",
]


class CompanyRoleCreateIn(StrictBody):
  party_id: _Uuid | None = Field(None, description="The person, when already in the register.")
  name: _Name | None = Field(None, description="Or their name.")
  kind: PartyKind | None = Field(None, description="person (default) or company (a revisionsbolag).")
  org_number: _OrgNumber | None = Field(None, description="A company's org number. Never a personnummer.")
  role: AssignableRoleKind
  valid_from: SaneIsoDate = Field(description="First day in the role.")
  registered_at: SaneIsoDate | None = Field(None, description="When Bolagsverket registered it.")
  decision_id: _Uuid | None = None


class CompanyRoleEndBody(StrictBody):
  valid_to: SaneIsoDate = Field(description="Last day in the role.")
  # Not `reason`: that name is the agent's own reason on every staging tool.
  end_reason: Annotated[ZString, trim(), max_len(500)] | None = Field(
    None,
    description="Why the role ended, kept on the role (e.g. avgick på egen begäran).",
  )


class _CompanyRoleId(StrictBody):
  company_role_id: _Uuid = Field(description="The role (company_role_id).")


class CompanyRoleEndIn(CompanyRoleEndBody, _CompanyRoleId):
  pass


class SignatoryRuleSetIn(StrictBody):
  rule_text: Annotated[ZString, trim(), min_len(1), max_len(2000)]
  valid_from: SaneIsoDate
  registered_at: SaneIsoDate | None = None
  decision_id: _Uuid | None = None


class BeneficialOwnerIn(StrictBody):
  party_id: _Uuid
  extent: Annotated[ZString, trim(), max_len(500)] | None = Field(None, description="Nature and extent of the interest; default from the aktiebok.")
  control: BoControlKind | None = None


class BeneficialOwnersConfirmIn(StrictBody):
  assessed_on: SaneIsoDate = Field(description="The day of the investigation.")
  conclusion: Literal["owners_identified", "no_beneficial_owner"]
  owners: Annotated[list[BeneficialOwnerIn], max_len(50)]
  basis: Annotated[ZString, trim(), max_len(2000)] | None = Field(
    None,
    description="What the assessment rests on; default \"Aktieboken per <date>\".",
  )
  family_aggregation_checked: ZBool = Field(description="Close family holdings were counted together (LRVH 1:5).")
  family_note: Annotated[ZString, trim(), max_len(2000)] | None = None
  control_agreements: ZBool = Field(description="Control by agreement or board appointment rights exists (LRVH 1:3-4).")
  control_note: Annotated[ZString, trim(), max_len(2000)] | None = None
