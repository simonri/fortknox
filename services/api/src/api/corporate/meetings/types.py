"""Meetings, decisions and minutes (ABL 7 kap., 8:24-26; port of src/lib/bolaget/meetings/types.ts): the shared vocabulary.
Pure data; every enum mirrors a CHECK of the schema."""

from decimal import Decimal
from typing import Any, Final, Literal, TypedDict, get_args

type MeetingKind = Literal["arsstamma", "extra_stamma", "styrelsemote", "per_capsulam"]
MEETING_KINDS: Final[tuple[MeetingKind, ...]] = get_args(MeetingKind.__value__)
# Which body decides: the bolagsstämma or the styrelse.
type MeetingOrgan = Literal["bolagsstamma", "styrelse"]
MEETING_ORGANS: Final[tuple[MeetingOrgan, ...]] = get_args(MeetingOrgan.__value__)
type MeetingStatus = Literal["draft", "held", "signed"]
MEETING_STATUSES: Final[tuple[MeetingStatus, ...]] = get_args(MeetingStatus.__value__)
type DecisionKind = Literal[
  "faststallande_rr_br",
  "resultatdisposition",
  "utdelning",
  "ansvarsfrihet",
  "val_styrelse",
  "val_revisor",
  "arvoden",
  "andrad_bolagsordning",
  "nyemission",
  "fondemission",
  "minskning",
  "optioner",
  "aterbetalning_villkorat_tillskott",
  "ovrigt",
]
DECISION_KINDS: Final[tuple[DecisionKind, ...]] = get_args(DecisionKind.__value__)
# Decisions a later wave books or registers (capital events); this wave only stores their terms.
CAPITAL_DECISION_KINDS: Final[tuple[DecisionKind, ...]] = (
  "utdelning",
  "nyemission",
  "fondemission",
  "minskning",
  "optioner",
  "aterbetalning_villkorat_tillskott",
)
# Decisions that change who holds a role (company_roles).
ROLE_DECISION_KINDS: Final[tuple[DecisionKind, ...]] = ("val_styrelse", "val_revisor")
type DecisionOutcome = Literal["bifallen", "avslagen", "bordlagd"]
DECISION_OUTCOMES: Final[tuple[DecisionOutcome, ...]] = get_args(DecisionOutcome.__value__)
type AttendeeCapacity = Literal["aktieagare", "ombud", "styrelseledamot", "styrelsesuppleant", "vd", "revisor", "ovrig"]
ATTENDEE_CAPACITIES: Final[tuple[AttendeeCapacity, ...]] = get_args(AttendeeCapacity.__value__)
# Swedish labels for the PDFs and agent output (UI copy comes from messages).
MEETING_KIND_LABELS_SV: Final[dict[MeetingKind, str]] = {
  "arsstamma": "Årsstämma",
  "extra_stamma": "Extra bolagsstämma",
  "styrelsemote": "Styrelsemöte",
  "per_capsulam": "Beslut per capsulam",
}
DECISION_KIND_LABELS_SV: Final[dict[DecisionKind, str]] = {
  "faststallande_rr_br": "Fastställande av resultat- och balansräkning",
  "resultatdisposition": "Disposition av resultatet",
  "utdelning": "Utdelning",
  "ansvarsfrihet": "Ansvarsfrihet",
  "val_styrelse": "Val av styrelse",
  "val_revisor": "Val av revisor",
  "arvoden": "Arvoden",
  "andrad_bolagsordning": "Ändring av bolagsordningen",
  "nyemission": "Nyemission",
  "fondemission": "Fondemission",
  "minskning": "Minskning av aktiekapitalet",
  "optioner": "Teckningsoptioner",
  "aterbetalning_villkorat_tillskott": "Återbetalning av villkorat aktieägartillskott",
  "ovrigt": "Övrigt",
}
OUTCOME_LABELS_SV: Final[dict[DecisionOutcome, str]] = {
  "bifallen": "Bifallen",
  "avslagen": "Avslagen",
  "bordlagd": "Bordlagd",
}
CAPACITY_LABELS_SV: Final[dict[AttendeeCapacity, str]] = {
  "aktieagare": "Aktieägare",
  "ombud": "Ombud",
  "styrelseledamot": "Styrelseledamot",
  "styrelsesuppleant": "Styrelsesuppleant",
  "vd": "Verkställande direktör",
  "revisor": "Revisor",
  "ovrig": "Övrig",
}


class VotingListHolder(TypedDict):
  """One row of the röstlängd (ABL 7:48): names, shares and votes, never a personnummer."""

  party_id: str
  name: str
  kind: Literal["person", "company"]
  shares: int
  votes: Decimal
  present: bool
  # The ombud who represented the holder, when someone did.
  proxy_name: str | None


class VotingList(TypedDict):
  # The aktiebok day the list was taken from: the meeting date.
  as_of: str
  total_shares: int
  total_votes: Decimal
  holders: list[VotingListHolder]


class Attendee(TypedDict):
  party_id: str | None
  name: str
  capacity: AttendeeCapacity
  present: bool


class MeetingRecord(TypedDict):
  """A meeting row as stored (corporate_meetings)."""

  id: str
  kind: MeetingKind
  organ: MeetingOrgan
  sequence_number: int | None
  meeting_date: str
  meeting_time: str | None
  place: str | None
  is_digital: bool
  chair_party_id: str | None
  secretary_party_id: str | None
  adjuster_party_ids: list[str]
  kallelse_date: str | None
  kallelse_method: str | None
  fiscal_period_id: str | None
  voting_list: VotingList | dict[str, Any]
  attendees: list[Attendee]
  notes: str | None
  status: MeetingStatus
  held_at: str | None
  signed_at: str | None
  signature_names: str | None
  minutes_document_id: str | None
  signed_document_id: str | None
  signing_request_id: str | None
  created_at: str
  updated_at: str


class DecisionRecord(TypedDict):
  """A decision row as stored (corporate_decisions)."""

  id: str
  meeting_id: str
  item_number: int
  kind: DecisionKind
  title: str
  text: str | None
  payload: dict[str, Any]
  outcome: DecisionOutcome
  votes_for: Decimal | None
  votes_against: Decimal | None
  votes_abstained: Decimal | None
  reservations: str | None
  created_at: str
  updated_at: str


MEETING_COLUMNS: Final = (
  "id, kind, organ, sequence_number, meeting_date, meeting_time, place, is_digital, chair_party_id, "
  + "secretary_party_id, adjuster_party_ids, kallelse_date, kallelse_method, fiscal_period_id, voting_list, "
  + "attendees, notes, status, held_at, signed_at, signature_names, minutes_document_id, signed_document_id, "
  + "signing_request_id, created_at, updated_at"
)
DECISION_COLUMNS: Final = (
  "id, meeting_id, item_number, kind, title, text, payload, outcome, votes_for, votes_against, votes_abstained, reservations, created_at, updated_at"
)


def organ_of(kind: MeetingKind, per_capsulam_organ: MeetingOrgan | None = None) -> MeetingOrgan:
  """The body the kind decides for; per capsulam says so itself."""
  if kind in ("arsstamma", "extra_stamma"):
    return "bolagsstamma"
  if kind == "styrelsemote":
    return "styrelse"
  return per_capsulam_organ if per_capsulam_organ is not None else "bolagsstamma"
