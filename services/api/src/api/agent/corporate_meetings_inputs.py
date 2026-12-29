"""The request contracts of the meeting operations (src/lib/operations/corporate-meetings.ts, agent.api.19), ported ahead
by corporate.api.01 for the dashboard's doors (owner values, RULINGS 1; pinned to the TS by tests/parity/corporate).
agent adds the operations themselves and keeps these. Names and party ids only: never a personnummer."""

from typing import Annotated, Any

from pydantic import Field

from api.common.invariants.zod import SaneIsoDateSchema as SaneIsoDate
from api.common.zod import OMIT, ZBool, ZInt, ZMoney, ZString, gte, lte, max_len, min_len, regex, trim, uuid
from api.corporate.meetings.types import AttendeeCapacity, DecisionKind, DecisionOutcome, MeetingKind, MeetingOrgan
from api.corporate.strict import StrictBody

type _Uuid = Annotated[ZString, uuid()]
type _Name = Annotated[ZString, trim(), min_len(1), max_len(200)]


class _MeetingFields(StrictBody):
  meeting_time: Annotated[ZString, regex(r"^[0-2][0-9]:[0-5][0-9]$")] | None = Field(None, description="HH:MM.")
  place: Annotated[ZString, trim(), max_len(200)] | None = None
  chair_party_id: _Uuid | None = Field(
    None,
    description="Ordförande, when in the register (party_id from gnubok_list_company_roles or the share register).",
  )
  chair_name: _Name | None = Field(None, description="Or the chair's name.")
  secretary_party_id: _Uuid | None = Field(None, description="Protokollförare.")
  secretary_name: _Name | None = None
  adjuster_party_ids: Annotated[list[_Uuid], max_len(10)] | None = Field(None, description="Justerare (replaces the list).")
  adjuster_names: Annotated[list[_Name], max_len(10)] | None = None
  kallelse_date: SaneIsoDate | None = Field(None, description="The day the kallelse was sent.")
  kallelse_method: Annotated[ZString, trim(), max_len(200)] | None = Field(None, description="How, e.g. \"e-post till samtliga aktieägare\".")
  fiscal_period_id: _Uuid | None = Field(None, description="Årsstämma: the fiscal year whose årsredovisning it adopts.")
  notes: Annotated[ZString, trim(), max_len(4000)] | None = None


class _NewMeeting(StrictBody):
  kind: MeetingKind = Field(description="arsstamma, extra_stamma, styrelsemote or per_capsulam.")
  organ: MeetingOrgan | None = Field(
    None,
    description="per_capsulam only: bolagsstamma (all shareholders sign) or styrelse (all board members sign).",
  )
  meeting_date: SaneIsoDate = Field(description="The meeting day (YYYY-MM-DD); may be in the future for a planned meeting.")
  is_digital: ZBool | None = None
  use_template: ZBool | None = Field(
    None,
    description="Start from the agenda (default true). An årsstämma is prefilled from the årsredovisning and the roles.",
  )


class CreateMeetingIn(_MeetingFields, _NewMeeting):
  pass


class PresenceIn(StrictBody):
  party_id: _Uuid
  present: ZBool
  proxy_name: _Name | None = Field(None, description="The ombud's name.")


class AttendeeIn(StrictBody):
  party_id: _Uuid | None = None
  name: _Name
  capacity: AttendeeCapacity
  present: ZBool


class _MeetingWhen(StrictBody):
  meeting_date: SaneIsoDate = Field(OMIT, description="Moving the date takes the röstlängd from the aktiebok again.")
  is_digital: ZBool = OMIT


class MeetingPatchBody(_MeetingFields, _MeetingWhen):
  """The meeting is in the path."""

  presence: Annotated[list[PresenceIn], max_len(500)] | None = Field(None, description="Röstlängd: who was present or represented.")
  attendees: Annotated[list[AttendeeIn], max_len(100)] | None = Field(
    None,
    description="Others present (board, VD, revisor, guests); replaces the list.",
  )
  refresh_voting_list: ZBool | None = Field(None, description="Take the röstlängd from the aktiebok again.")


class _MeetingId(StrictBody):
  corporate_meeting_id: _Uuid = Field(description="The meeting (corporate_meeting_id).")


class UpdateMeetingIn(MeetingPatchBody, _MeetingId):
  pass


class DecisionBody(StrictBody):
  corporate_decision_id: _Uuid | None = Field(None, description="Change this decision; omit to add one.")
  item_number: Annotated[ZInt, gte(1), lte(999)] | None = Field(
    None,
    description="The paragraph (§); a taken number moves the later ones down. Default: before the closing item.",
  )
  kind: DecisionKind | None = Field(None, description="Required for a new decision.")
  title: Annotated[ZString, trim(), min_len(1), max_len(300)] | None = None
  text: Annotated[ZString, trim(), max_len(8000)] | None = Field(
    None,
    description="The decision as the minutes word it; null composes it from the payload.",
  )
  payload: dict[str, Any] | None = Field(
    None,
    description="Terms per kind, e.g. utdelning {amount_per_share, share_count, total_amount, payment_date}; "
    + "val_styrelse {members:[{party_id|name, role}], term}; nyemission {share_count, price_per_share}. Names and party ids only.",
  )
  outcome: DecisionOutcome | None = Field(None, description="bifallen (default), avslagen or bordlagd.")
  votes_for: Annotated[ZMoney, gte(0), lte(1e12)] | None = Field(None, description="Votes (röster) for, when it went to a vote.")
  votes_against: Annotated[ZMoney, gte(0), lte(1e12)] | None = None
  votes_abstained: Annotated[ZMoney, gte(0), lte(1e12)] | None = None
  reservations: Annotated[ZString, trim(), max_len(2000)] | None = Field(None, description="Reservation or dissent to note (ABL 8:24).")


class RecordDecisionIn(DecisionBody, _MeetingId):
  pass
