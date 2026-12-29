"""Bolaget registers (port of src/lib/bolaget/types.ts): the shared vocabulary of the aktiebok (ABL 5-6 kap.), the roles over
time (ABL 8 kap.) and the verkliga huvudmän (LRVH). Pure data; every enum mirrors a CHECK of the schema."""

from decimal import Decimal
from typing import Any, Final, Literal, NotRequired, TypedDict, get_args

type CompanyRoleKind = Literal[
  "styrelseledamot",
  "styrelseordforande",
  "styrelsesuppleant",
  "vd",
  "vice_vd",
  "sarskild_firmatecknare",
  "revisor",
  "huvudansvarig_revisor",
  "revisorssuppleant",
  "verklig_huvudman",
  "kontaktperson",
]
COMPANY_ROLE_KINDS: Final[tuple[CompanyRoleKind, ...]] = get_args(CompanyRoleKind.__value__)
# Ordinarie styrelseledamöter: the chair is one too (ABL 8:17). Suppleanter are not.
BOARD_MEMBER_ROLES: Final[tuple[CompanyRoleKind, ...]] = ("styrelseordforande", "styrelseledamot")
# The roles whose own shareholdings the aktiebok notes (ABL 8:45): board members, suppleanter and the VD.
HOLDINGS_FLAG_ROLES: Final[tuple[CompanyRoleKind, ...]] = ("styrelseordforande", "styrelseledamot", "styrelsesuppleant", "vd", "vice_vd")
type RoleSource = Literal["registry_tic", "person", "decision", "document"]
ROLE_SOURCES: Final[tuple[RoleSource, ...]] = get_args(RoleSource.__value__)
# Swedish label per role, for the PDFs and agent output (UI copy comes from messages).
ROLE_LABELS_SV: Final[dict[CompanyRoleKind, str]] = {
  "styrelseledamot": "Styrelseledamot",
  "styrelseordforande": "Styrelseordförande",
  "styrelsesuppleant": "Styrelsesuppleant",
  "vd": "Verkställande direktör",
  "vice_vd": "Vice verkställande direktör",
  "sarskild_firmatecknare": "Särskild firmatecknare",
  "revisor": "Revisor",
  "huvudansvarig_revisor": "Huvudansvarig revisor",
  "revisorssuppleant": "Revisorssuppleant",
  "verklig_huvudman": "Verklig huvudman",
  "kontaktperson": "Kontaktperson",
}
type ShareEventKind = Literal[
  "bildande",
  "ingaende",
  "nyemission",
  "fondemission",
  "overlatelse",
  "indragning",
  "omvandling",
  "split",
  "sammanlaggning",
  "aktiebrev",
  "pant",
  "nyttjanderatt",
  "anteckning",
  "rattelse",
]
SHARE_EVENT_KINDS: Final[tuple[ShareEventKind, ...]] = get_args(ShareEventKind.__value__)
# Kinds that put share numbers into the register: the issues, and an opening holding (ingaende), which enters shares
# that already existed in the register the company kept before.
ISSUE_KINDS: Final[tuple[ShareEventKind, ...]] = ("bildande", "ingaende", "nyemission", "fondemission")
# Kinds that move or end shares a holder has.
HOLDER_KINDS: Final[tuple[ShareEventKind, ...]] = ("overlatelse", "indragning", "omvandling")
# Kinds that renumber every share.
RENUMBER_KINDS: Final[tuple[ShareEventKind, ...]] = ("split", "sammanlaggning")
# Kinds that change who holds what (the rest are notes on shares).
HOLDING_KINDS: Final[tuple[ShareEventKind, ...]] = (*ISSUE_KINDS, *HOLDER_KINDS, *RENUMBER_KINDS)
SHARE_EVENT_LABELS_SV: Final[dict[ShareEventKind, str]] = {
  "bildande": "Bildande",
  "ingaende": "Ingående innehav",
  "nyemission": "Nyemission",
  "fondemission": "Fondemission",
  "overlatelse": "Överlåtelse",
  "indragning": "Indragning",
  "omvandling": "Omvandling",
  "split": "Split",
  "sammanlaggning": "Sammanläggning",
  "aktiebrev": "Aktiebrev",
  "pant": "Pantsättning",
  "nyttjanderatt": "Nyttjanderätt",
  "anteckning": "Anteckning",
  "rattelse": "Rättelse",
}
type TransferReason = Literal["kop", "gava", "arv", "testamente", "bodelning", "byte", "apport", "annat"]
TRANSFER_REASONS: Final[tuple[TransferReason, ...]] = get_args(TransferReason.__value__)
TRANSFER_REASON_LABELS_SV: Final[dict[TransferReason, str]] = {
  "kop": "Köp",
  "gava": "Gåva",
  "arv": "Arv",
  "testamente": "Testamente",
  "bodelning": "Bodelning",
  "byte": "Byte",
  "apport": "Apport",
  "annat": "Annat",
}
type ForbehallKey = Literal["samtycke", "forkop", "hembud", "omvandling", "inlosen"]
FORBEHALL_KEYS: Final[tuple[ForbehallKey, ...]] = get_args(ForbehallKey.__value__)
# The förbehåll and the ABL section that allows each (noted per ABL 5:5 and 6:2).
FORBEHALL_LABELS_SV: Final[dict[ForbehallKey, str]] = {
  "samtycke": "Samtyckesförbehåll (4 kap. 8 § ABL)",
  "forkop": "Förköpsförbehåll (4 kap. 18 § ABL)",
  "hembud": "Hembudsförbehåll (4 kap. 27 § ABL)",
  "omvandling": "Omvandlingsförbehåll (4 kap. 6 § ABL)",
  "inlosen": "Inlösenförbehåll (20 kap. 31 § ABL)",
}
type PartyKind = Literal["person", "company"]


class ShareClass(TypedDict):
  """A share class as the registers read it."""

  id: str
  code: str
  name: str | None
  votes_per_share: Decimal
  forbehall_samtycke: bool
  forbehall_forkop: bool
  forbehall_hembud: bool
  forbehall_omvandling: bool
  forbehall_inlosen: bool
  forbehall_text: str | None
  bolagsordning_reference: str | None


class ShareEvent(TypedDict):
  """One aktiebok entry as stored (share_register_events)."""

  id: str
  event_number: int
  # The day the entry belongs to in the register: the day of the event while the register is set up, the day the
  # entry is made once it is in use.
  event_date: str
  # The day of the event, when it is earlier than event_date; else null.
  occurred_on: NotRequired[str | None]
  kind: ShareEventKind
  share_class_id: str | None
  to_share_class_id: str | None
  from_party_id: str | None
  to_party_id: str | None
  range_start: int | None
  range_end: int | None
  transfer_reason: TransferReason | None
  price_total: Decimal | None
  ratio: int | None
  aktiebrev_number: str | None
  aktiebrev_action: Literal["issued", "returned"] | None
  counterparty_party_id: str | None
  note_status: Literal["open", "closed"] | None
  corrects_event_id: str | None
  registered_on: str | None
  decision_id: str | None
  document_id: str | None
  journal_entry_id: str | None
  note: str | None
  created_at: str
  created_via: NotRequired[Literal["app", "api", "mcp"]]


class HoldingRange(TypedDict):
  """One holding: a range of share numbers of one class held by one party."""

  share_class_id: str
  party_id: str
  range_start: int
  range_end: int


class CompanyRole(TypedDict):
  """A role row (company_roles)."""

  id: str
  party_id: str
  role: CompanyRoleKind
  valid_from: str | None
  valid_to: str | None
  source: RoleSource
  decision_id: str | None
  registered_at: str | None
  details: dict[str, Any]
  created_at: str


class SignatoryRule(TypedDict):
  """A signatory rule row (company_signatory_rules)."""

  id: str
  rule_text: str
  valid_from: str | None
  valid_to: str | None
  source: RoleSource
  registered_at: str | None


class PartyAddress(TypedDict):
  line1: str | None
  line2: str | None
  postal_code: str | None
  city: str | None
  country: str | None


class RegisterParty(TypedDict):
  """A party as the registers show it: never the personnummer itself."""

  party_id: str
  name: str
  kind: PartyKind
  org_number: str | None
  # "XXXXXXXX-1234", or null when no personnummer is on file.
  personnummer_masked: str | None
  # The "annat identifieringsnummer" of a holder without a Swedish personnummer or organisationsnummer (ABL 5:5 p.
  # 2), masked like the personnummer: all but its last four characters. Null when none is on file.
  foreign_id_masked: str | None
  birth_date: str | None
  address: PartyAddress | None
  email: str | None
