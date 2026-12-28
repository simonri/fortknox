"""Meetings and their decisions in the database (corporate_meetings, corporate_decisions; port of src/lib/bolaget/meetings/store.ts):
create from a template, change while the minutes are open, record a decision, hold the meeting, delete a draft. The database freezes
signed minutes (corporate_meetings_guard, corporate_decisions_guard); these services check the same first so the answer says why in
Swedish.

Holding an årsstämma writes the AGM date and the disposition outcome to the årsredovisning narrative (agm_date, agm_disposition_outcome,
agm_disposition_decision): the fastställelseintyg reads them from there, so the meeting is their one source. Every change syncs the
meeting's deadlines (deadlines.source_key bolaget:meeting:<id>:<key>).

Names and party ids only: no personnummer in a meeting, a decision, a snapshot or an answer."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final, Literal, TypedDict, cast
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.dates import add_months_iso, today_iso_stockholm
from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.corporate import people, service, share_register
from api.corporate import repository as corporate_repository
from api.corporate.capital.values import warning
from api.corporate.meetings import repository, template
from api.corporate.meetings.effects import changes_roles, register_effects_from
from api.corporate.meetings.errors import MeetingError, meeting_operation
from api.corporate.meetings.minutes_text import MinutesTextContext, decision_text
from api.corporate.meetings.payloads import parse_decision_payload
from api.corporate.meetings.repository import MeetingFiscalPeriod
from api.corporate.meetings.rules import DecisionShape, MeetingShape, justerare_state, meeting_deadlines, voting_list_of
from api.corporate.meetings.template import DecisionDraft
from api.corporate.meetings.types import (
  DECISION_KIND_LABELS_SV,
  MEETING_KIND_LABELS_SV,
  Attendee,
  AttendeeCapacity,
  DecisionKind,
  DecisionOutcome,
  DecisionRecord,
  MeetingKind,
  MeetingOrgan,
  MeetingRecord,
  MeetingStatus,
  VotingList,
  organ_of,
)
from api.corporate.people import PartyRef, PartyRefError
from api.corporate.system_deadlines import SystemDeadlineDraft, write_system_deadline
from api.customers.personal_number_shape import looks_like_swedish_personal_number

type Warnings = list[dict[str, str]]


# -- Records --


async def load_meeting_record(session: AsyncSession, company_id: UUID, meeting_id: str) -> MeetingRecord | None:
  return await repository.meeting(session, company_id, meeting_id)


async def load_meeting_records(session: AsyncSession, company_id: UUID, *, kind: str | None = None, fiscal_period_id: str | None = None) -> list[MeetingRecord]:
  return await repository.meetings(session, company_id, kind=kind, fiscal_period_id=fiscal_period_id)


async def load_decision_records(session: AsyncSession, company_id: UUID, meeting_id: str) -> list[DecisionRecord]:
  return await repository.decisions(session, company_id, meeting_id)


async def _require_meeting(ctx: OperationContext, meeting_id: str) -> MeetingRecord:
  meeting = await repository.meeting(ctx.session, ctx.company_id, meeting_id)
  if not meeting:
    raise MeetingError("CORPORATE_MEETING_NOT_FOUND")
  return meeting


async def _require_open(ctx: OperationContext, meeting_id: str) -> MeetingRecord:
  """The meeting, its minutes neither signed nor out for signing."""
  meeting = await _require_meeting(ctx, meeting_id)
  if meeting["status"] == "signed":
    raise MeetingError("CORPORATE_MEETING_LOCKED")
  if meeting["signing_request_id"]:
    raise MeetingError("CORPORATE_MEETING_SIGNING_PENDING")
  return meeting


# -- Parties --


_UUID: Final = js_re(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", "i")
_PERSONNUMMER: Final = js_re(r"\b\d{6}(?:\d{2})?[-+]?\d{4}\b")
_OFFICERS: Final = {"chair": "ordföranden", "secretary": "protokollföraren"}


def _refuse_personnummer(value: Any, depth: int = 0) -> None:
  """Refuse a personnummer anywhere in a meeting's or decision's text fields."""
  if depth > 6:
    return
  if isinstance(value, str):
    # An id is not text: a uuid can start with eight digits and a dash.
    if _UUID.search(value):
      return
    if any(looks_like_swedish_personal_number(m.group()) for m in _PERSONNUMMER.finditer(value)):
      raise PartyRefError(
        "BOLAGET_PERSONNUMMER_IN_APP_ONLY", "Ett personnummer registreras bara i Fortknox, under Aktiebok, aldrig i ett protokoll eller ett anrop."
      )
  elif isinstance(value, Mapping):
    for item in value.values():
      _refuse_personnummer(item, depth + 1)
  elif isinstance(value, list | tuple):
    for item in value:
      _refuse_personnummer(item, depth + 1)


def _officer_picks(input_: Mapping[str, Any]) -> dict[str, PartyRef | None]:
  """The chair and the secretary the input names: an existing register party or a new one by name, None to clear. One the input does not
  mention is left out."""
  picks: dict[str, PartyRef | None] = {}
  for officer in _OFFICERS:
    if f"{officer}_party_id" in input_ or f"{officer}_name" in input_:
      party_id, name = input_.get(f"{officer}_party_id") or None, input_.get(f"{officer}_name")
      picks[officer] = {"party_id": party_id, "name": name} if party_id or js_trim(name or "") else None
  return picks


def _adjuster_picks(input_: Mapping[str, Any]) -> list[PartyRef] | None:
  """The justerare the input names, None when it does not mention them."""
  if "adjuster_party_ids" not in input_ and "adjuster_names" not in input_:
    return None
  ids, names = input_.get("adjuster_party_ids") or [], input_.get("adjuster_names") or []
  return [*({"party_id": party_id, "name": None} for party_id in ids), *({"party_id": None, "name": name} for name in names if js_trim(name))]


async def _check_picks(ctx: OperationContext, officers: Mapping[str, PartyRef | None], adjusters: Sequence[PartyRef]) -> None:
  """Every pick, before anything is written."""
  for ref, label in [*((ref, _OFFICERS[officer]) for officer, ref in officers.items()), *((ref, "justeraren") for ref in adjusters)]:
    if ref is None:
      continue
    if ref["party_id"]:
      await people.assert_parties_in_company(ctx.session, ctx.company_id, [ref["party_id"]])
    else:
      people.check_party_ref({"name": ref["name"], "kind": "person"}, label)


async def _resolve(ctx: OperationContext, ref: PartyRef) -> str:
  return await people.ensure_register_party(ctx, {**ref, "kind": "person"})


async def _resolved_picks(ctx: OperationContext, officers: Mapping[str, PartyRef | None], adjusters: Sequence[PartyRef] | None) -> dict[str, Any]:
  """The meeting columns the picks fill, new names registered."""
  values: dict[str, Any] = {f"{officer}_party_id": await _resolve(ctx, ref) if ref else None for officer, ref in officers.items()}
  if adjusters is not None:
    values["adjuster_party_ids"] = list(dict.fromkeys([await _resolve(ctx, ref) for ref in adjusters]))
  return values


def _payload_party_ids(value: Any, depth: int = 0) -> list[str]:
  """Every party_id a payload names (val_styrelse members, ansvarsfrihet persons, ...)."""
  if depth > 6:
    return []
  if isinstance(value, list):
    return [party_id for item in value for party_id in _payload_party_ids(item, depth + 1)]
  if not isinstance(value, Mapping):
    return []
  return [
    party_id for key, item in value.items() for party_id in ([item] if key == "party_id" and isinstance(item, str) else _payload_party_ids(item, depth + 1))
  ]


# -- Röstlängd and attendance --


async def voting_list_snapshot(ctx: OperationContext, day: str, previous: VotingList | None = None) -> VotingList:
  """The röstlängd on the meeting day, from the aktiebok (ABL 7:48): every holder with shares and votes, names only. Presence and ombud
  carry over from the previous list by party."""
  data = await share_register.load_share_register_data(ctx, day)
  before = {h["party_id"]: h for h in previous["holders"]} if previous else {}
  summary, parties = data["summary"], data["parties"]

  def holder(h: Mapping[str, Any]) -> Any:
    party, prev = parties.get(h["party_id"]), before.get(h["party_id"])
    return {
      "party_id": h["party_id"],
      "name": party["name"] if party else "okänd",
      "kind": party["kind"] if party else "person",
      "shares": h["shares"],
      "votes": h["votes"],
      "present": prev["present"] if prev else True,
      "proxy_name": prev["proxy_name"] if prev else None,
    }

  return {
    "as_of": day,
    "total_shares": summary["total_shares"],
    "total_votes": summary["total_votes"],
    "holders": [holder(h) for h in summary["holders"]],
  }


def _with_presence(voting_list: VotingList, presence: Sequence[Mapping[str, Any]]) -> VotingList:
  """Presence and ombud per holder; an ombud the input does not mention stays."""
  by_id = {p["party_id"]: p for p in presence}

  def marked(h: Any) -> Any:
    p = by_id.get(h["party_id"])
    if p is None:
      return h
    proxy = (js_trim(p["proxy_name"] or "") or None) if "proxy_name" in p else h["proxy_name"]
    return {**h, "present": p["present"], "proxy_name": proxy}

  return {**voting_list, "holders": [marked(h) for h in voting_list["holders"]]}


# The capacities of a board meeting, the one that wins first, by the roles that give them.
_CAPACITY_BY_ROLE: Final[dict[str, AttendeeCapacity]] = {
  "styrelseordforande": "styrelseledamot",
  "styrelseledamot": "styrelseledamot",
  "styrelsesuppleant": "styrelsesuppleant",
  "vd": "vd",
}
_CAPACITY_ORDER: Final[tuple[AttendeeCapacity, ...]] = ("styrelseledamot", "styrelsesuppleant", "vd")


def board_attendees(roles: Mapping[str, Any]) -> list[Attendee]:
  """A board meeting starts with the board, suppleanter and VD in office, all present. `roles`: the RolesView load_roles answers."""
  out: dict[str, Attendee] = {}
  for r in roles["roles"]:
    capacity = _CAPACITY_BY_ROLE.get(r["role"])
    if not r["active"] or not capacity:
      continue
    existing = out.get(r["party_id"])
    if existing and _CAPACITY_ORDER.index(existing["capacity"]) <= _CAPACITY_ORDER.index(capacity):
      continue
    out[r["party_id"]] = {"party_id": r["party_id"], "name": r["party"]["name"] if r["party"] else "okänd", "capacity": capacity, "present": True}
  return list(out.values())


# -- Deadlines and the årsredovisning --


def meeting_shape(meeting: MeetingRecord) -> MeetingShape:
  return cast(MeetingShape, {key: meeting[key] for key in MeetingShape.__annotations__})  # type: ignore[literal-required]


def _deadline_prefix(meeting_id: str) -> str:
  return f"bolaget:meeting:{meeting_id}:"


async def sync_meeting_deadlines(ctx: OperationContext, meeting: MeetingRecord, decisions: Sequence[DecisionRecord], *, roles_changed: bool) -> int:
  """Bring the meeting's deadlines in line with its state: add the ones it raises, move a changed date, remove the ones it no longer
  raises. A deadline a person completed or dismissed stays as they left it."""
  prefix, today = _deadline_prefix(meeting["id"]), today_iso_stockholm()
  drafts = {f"{prefix}{d.key}": d for d in meeting_deadlines(meeting_shape(meeting), decisions, today, roles_changed=roles_changed)}
  existing = {row["source_key"]: row for row in await corporate_repository.deadlines_with_prefix(ctx.session, ctx.company_id, prefix)}
  for key, d in drafts.items():
    draft = SystemDeadlineDraft(source_key=key, title=d.title, due_on=d.due_on, notes=d.notes, priority=d.priority)
    await write_system_deadline(ctx.session, ctx.company_id, draft, existing.get(key), today)
  gone = [row["id"] for key, row in existing.items() if key not in drafts and not row["dismissed_at"] and not row["is_completed"]]
  if gone:
    await corporate_repository.delete_deadlines(ctx.session, ctx.company_id, gone)
  return len(drafts)


class AgmFields(TypedDict):
  fiscal_period_id: str
  agm_date: str
  agm_disposition_outcome: Literal["proposal_approved", "alternative_decision"] | None
  agm_disposition_decision: str | None


def agm_fields(meeting: MeetingRecord, decisions: Sequence[DecisionRecord]) -> AgmFields | None:
  """What a held årsstämma writes to the årsredovisning narrative: the AGM date once the stämma adopted the resultaträkning and
  balansräkning, and whether the disposition followed the board's proposal (the fastställelseintyg states both). None when the meeting
  adopts nothing."""
  if meeting["kind"] != "arsstamma" or meeting["status"] == "draft" or not meeting["fiscal_period_id"]:
    return None
  adopted = {d["kind"]: d for d in reversed(decisions) if d["outcome"] == "bifallen"}
  if "faststallande_rr_br" not in adopted:
    return None
  fields: AgmFields = {
    "fiscal_period_id": meeting["fiscal_period_id"],
    "agm_date": meeting["meeting_date"],
    "agm_disposition_outcome": None,
    "agm_disposition_decision": None,
  }
  disposition = adopted.get("resultatdisposition")
  if disposition:
    parsed = parse_decision_payload("resultatdisposition", disposition["payload"])
    if parsed.ok and not parsed.payload["follows_board_proposal"]:
      written = js_slice(decision_text(disposition, _plain_text_context(meeting)), 2000)
      fields["agm_disposition_outcome"] = "alternative_decision"
      fields["agm_disposition_decision"] = written or "Stämman beslutade om en annan disposition än styrelsens förslag."
    else:
      fields["agm_disposition_outcome"] = "proposal_approved"
  return fields


def _plain_text_context(meeting: MeetingRecord) -> MinutesTextContext:
  """The context the minutes' sentences need, without names (the AGM decision text names none)."""
  return {
    "kind": meeting["kind"],
    "organ": meeting["organ"],
    "meeting_date": meeting["meeting_date"],
    "kallelse_date": meeting["kallelse_date"],
    "kallelse_method": meeting["kallelse_method"],
    "chair_name": None,
    "secretary_name": None,
    "adjuster_names": [],
    "justering": justerare_state(meeting_shape(meeting), 0),
    "fiscal_period": None,
    "has_auditor": False,
  }


async def sync_agm_to_narrative(ctx: OperationContext, meeting: MeetingRecord, decisions: Sequence[DecisionRecord]) -> dict[str, str] | None:
  """Write the AGM fields to the narrative (one source for the fastställelseintyg). Best effort: a failed write is a warning."""
  fields = agm_fields(meeting, decisions)
  if not fields:
    return None
  try:
    async with ctx.session.begin_nested():
      await repository.save_agm(
        ctx.session,
        ctx.company_id,
        ctx.user_id,
        fields["fiscal_period_id"],
        agm_date=fields["agm_date"],
        disposition_outcome=fields["agm_disposition_outcome"],
        disposition=fields["agm_disposition_decision"],
      )
  except SQLAlchemyError as error:
    ctx.log.warning("[bolaget] AGM fields not written to the narrative", companyId=str(ctx.company_id), meetingId=meeting["id"], error=str(error))
    return warning(
      "AGM_NOT_RECORDED",
      "Stämmodagen kunde inte skrivas till årsredovisningen. Ange den under Årsredovisning.",
      "The AGM date could not be written to the annual report. Enter it under the annual report.",
    )
  return None


async def after_meeting_change(ctx: OperationContext, meeting_id: str) -> Warnings:
  """After a change: the deadlines (and, for a held årsstämma, the narrative). Best effort; warnings out."""
  meeting = await repository.meeting(ctx.session, ctx.company_id, meeting_id)
  if not meeting:
    return []
  decisions = await repository.decisions(ctx.session, ctx.company_id, meeting_id)
  agm = await sync_agm_to_narrative(ctx, meeting, decisions)
  try:
    async with ctx.session.begin_nested():
      effects = await _effects(ctx, meeting, decisions)
      await sync_meeting_deadlines(ctx, meeting, decisions, roles_changed=changes_roles(effects))
  except Exception as error:
    ctx.log.warning("[bolaget] meeting deadlines not synced", companyId=str(ctx.company_id), meetingId=meeting_id, error=str(error))
  return [agm] if agm else []


async def _effects(ctx: OperationContext, meeting: MeetingRecord, decisions: Sequence[DecisionRecord]) -> Any:
  roles = await service.load_roles(ctx, meeting["meeting_date"])
  return register_effects_from(roles, cast(Sequence[DecisionShape], decisions), meeting["meeting_date"])


# -- Create --


def _arsstamma_date_warnings(meeting_date: str, period_end: str) -> Warnings:
  """Checks for an årsstämma's date against its fiscal year (ABL 7:10): warnings, never a refusal."""
  if meeting_date <= period_end:
    return [warning("ARSSTAMMA_BEFORE_YEAR_END", "Årsstämman ligger före räkenskapsårets slut.", "The AGM is dated before the end of the fiscal year.")]
  if meeting_date > add_months_iso(period_end, 6):
    return [
      warning(
        "ARSSTAMMA_LATE",
        "Årsstämman ska hållas inom sex månader från räkenskapsårets utgång (7 kap. 10 § aktiebolagslagen).",
        "The AGM is to be held within six months of the end of the fiscal year (ABL 7:10).",
      )
    ]
  return []


async def _require_fiscal_period(ctx: OperationContext, fiscal_period_id: str) -> MeetingFiscalPeriod:
  period = await repository.fiscal_period(ctx.session, ctx.company_id, fiscal_period_id)
  if not period:
    raise MeetingError("CORPORATE_MEETING_FISCAL_PERIOD_NOT_FOUND")
  return period


async def _agenda(ctx: OperationContext, kind: MeetingKind, organ: MeetingOrgan, period: MeetingFiscalPeriod | None, day: str) -> list[DecisionDraft]:
  if kind == "arsstamma" and period:
    return template.build_arsstamma_template(await template.load_arsstamma_template_input(ctx, period, day))
  return template.build_procedural_template(kind, organ)


@meeting_operation
async def create_meeting(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """A draft meeting. `input_`: a CreateMeetingIn; `organ` counts only per capsulam (whose decision, by default the stämma's), and
  `use_template` false starts it without an agenda."""
  _refuse_personnummer(input_)
  kind, day = input_["kind"], input_["meeting_date"]
  organ = organ_of(kind, input_.get("organ"))
  warnings: Warnings = []
  if kind == "arsstamma" and not input_.get("fiscal_period_id"):
    raise MeetingError("CORPORATE_MEETING_FISCAL_PERIOD_REQUIRED")
  period = await _require_fiscal_period(ctx, input_["fiscal_period_id"]) if input_.get("fiscal_period_id") else None
  if kind == "arsstamma" and period:
    warnings += _arsstamma_date_warnings(day, period["period_end"])
    if await repository.meetings(ctx.session, ctx.company_id, kind="arsstamma", fiscal_period_id=period["id"]):
      warnings.append(
        warning(
          "ARSSTAMMA_EXISTS",
          "Det finns redan en årsstämma för räkenskapsåret. En ny behövs bara för en fortsatt stämma.",
          "An AGM for this fiscal year already exists. A second one is only for a continued meeting.",
        )
      )
  officers, adjusters = _officer_picks(input_), _adjuster_picks(input_) or []
  await _check_picks(ctx, officers, adjusters)

  drafts = await _agenda(ctx, kind, organ, period, day) if input_.get("use_template") is not False else []
  voting_list = await voting_list_snapshot(ctx, day) if organ == "bolagsstamma" else None
  attendees = board_attendees(await service.load_roles(ctx, day)) if organ == "styrelse" and kind != "per_capsulam" else []
  is_digital = input_.get("is_digital") or False

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "kind": kind,
        "kind_label": MEETING_KIND_LABELS_SV[kind],
        "organ": organ,
        "meeting_date": day,
        "place": input_.get("place"),
        "is_digital": is_digital,
        "fiscal_period_id": period["id"] if period else None,
        "chair": officers.get("chair"),
        "secretary": officers.get("secretary"),
        "agenda": [{"item_number": i, "kind": d["kind"], "title": d["title"]} for i, d in enumerate(drafts, 1)],
        "voting_list": {"as_of": voting_list["as_of"], "holders": len(voting_list["holders"]), "total_shares": voting_list["total_shares"]}
        if voting_list
        else None,
        "attendees": [{"name": a["name"], "capacity": a["capacity"]} for a in attendees],
        "warnings": warnings,
      },
    )

  meeting_id = await repository.insert_meeting(
    ctx.session,
    ctx.company_id,
    kind=kind,
    organ=organ,
    meeting_date=day,
    meeting_time=input_.get("meeting_time"),
    place=js_trim(input_.get("place") or "") or None,
    is_digital=is_digital,
    **await _resolved_picks(ctx, officers, adjusters),
    kallelse_date=input_.get("kallelse_date"),
    kallelse_method=js_trim(input_.get("kallelse_method") or "") or None,
    fiscal_period_id=period["id"] if period else None,
    voting_list=voting_list or {},
    attendees=attendees,
    notes=js_trim(input_.get("notes") or "") or None,
    created_by=ctx.user_id,
  )
  for item_number, d in enumerate(drafts, 1):
    await repository.insert_decision(ctx.session, ctx.company_id, meeting_id, item_number=item_number, **d, created_by=ctx.user_id)
  warnings += await after_meeting_change(ctx, meeting_id)
  data = {"corporate_meeting_id": meeting_id, "kind": kind, "organ": organ, "meeting_date": day, "status": "draft", "decisions_count": len(drafts)}
  return OperationOutcome(ok=True, data=data, created=True, warnings=warnings)


# -- Update --


@meeting_operation
async def update_meeting(ctx: OperationContext, meeting_id: str, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """`input_`: a MeetingPatchBody, only the keys sent. The justerare and the attendees replace their lists; `presence` marks holders in the
  röstlängd; `refresh_voting_list` takes the röstlängd from the aktiebok again, as a moved date does."""
  _refuse_personnummer(input_)
  meeting = await _require_open(ctx, meeting_id)
  warnings: Warnings = []
  day = input_.get("meeting_date", meeting["meeting_date"])
  if input_.get("fiscal_period_id"):
    period = await _require_fiscal_period(ctx, input_["fiscal_period_id"])
    if meeting["kind"] == "arsstamma":
      warnings += _arsstamma_date_warnings(day, period["period_end"])
  elif "fiscal_period_id" in input_ and meeting["kind"] == "arsstamma":
    raise MeetingError("CORPORATE_MEETING_FISCAL_PERIOD_REQUIRED")
  officers, adjusters = _officer_picks(input_), _adjuster_picks(input_)
  await _check_picks(ctx, officers, adjusters or [])
  await people.assert_parties_in_company(ctx.session, ctx.company_id, [a["party_id"] for a in input_.get("attendees") or []])

  previous = voting_list_of(meeting)
  voting_list: VotingList | None = None
  if meeting["organ"] == "bolagsstamma" and (day != meeting["meeting_date"] or input_.get("refresh_voting_list")):
    voting_list = await voting_list_snapshot(ctx, day, previous)
  base = voting_list or previous
  if input_.get("presence") and base:
    voting_list = _with_presence(base, input_["presence"])

  if dry_run:
    preview = {
      "corporate_meeting_id": meeting["id"],
      "kind_label": MEETING_KIND_LABELS_SV[meeting["kind"]],
      "changes": dict(input_),
      "voting_list_refreshed": voting_list is not None,
      "warnings": warnings,
    }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  values = {key: input_[key] for key in ("meeting_date", "meeting_time", "is_digital", "kallelse_date", "fiscal_period_id") if key in input_}
  values |= {key: js_trim(input_[key] or "") or None for key in ("place", "kallelse_method", "notes") if key in input_}
  values |= await _resolved_picks(ctx, officers, adjusters)
  if voting_list is not None:
    values["voting_list"] = voting_list
  if "attendees" in input_:
    values["attendees"] = input_["attendees"] or []
  if values:
    await repository.update_meeting(ctx.session, ctx.company_id, meeting["id"], **values)
  warnings += await after_meeting_change(ctx, meeting["id"])
  return OperationOutcome(ok=True, data={"corporate_meeting_id": meeting["id"], "status": meeting["status"]}, warnings=warnings)


# -- Decisions --


def renumber(decisions: Sequence[Mapping[str, Any]], moved_id: str | None, item_number: int | None) -> dict[str, int]:
  """The order after placing `moved_id` at `item_number` (1-based); every paragraph numbered 1..n."""
  ordered = [d["id"] for d in sorted(decisions, key=lambda d: d["item_number"])]
  if moved_id in ordered and item_number is not None:
    ordered.remove(moved_id)
    ordered.insert(max(item_number - 1, 0), moved_id)
  return {decision_id: number for number, decision_id in enumerate(ordered, 1)}


def default_item_number(decisions: Sequence[Mapping[str, Any]]) -> int:
  """Where a new paragraph goes when no number is given: before a closing item, else last."""
  if not decisions:
    return 1
  last = sorted(decisions, key=lambda d: d["item_number"])[-1]
  number: int = last["item_number"]
  return number if last["kind"] == "ovrigt" and last["payload"].get("topic") == "avslutande" else number + 1


async def _write_numbers(ctx: OperationContext, decisions: Sequence[DecisionRecord], numbers: Mapping[str, int]) -> None:
  for d in decisions:
    if numbers[d["id"]] != d["item_number"]:
      await repository.update_decision(ctx.session, ctx.company_id, d["id"], item_number=numbers[d["id"]])


@meeting_operation
async def record_decision(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """`input_`: a RecordDecisionIn. `corporate_decision_id` changes that decision, else one is added (`created` says which); a taken
  `item_number` moves the later paragraphs down, and without one a new paragraph goes before the closing item."""
  _refuse_personnummer(input_)
  meeting = await _require_open(ctx, input_["corporate_meeting_id"])
  decisions = await repository.decisions(ctx.session, ctx.company_id, meeting["id"])
  decision_id = input_.get("corporate_decision_id")
  existing = next((d for d in decisions if d["id"] == decision_id), None)
  if decision_id and not existing:
    raise MeetingError("CORPORATE_DECISION_NOT_FOUND")
  kind: DecisionKind | None = input_.get("kind") or (existing["kind"] if existing else None)
  if not kind:
    raise MeetingError("CORPORATE_DECISION_PAYLOAD_INVALID", "Ange vilken sorts beslut det är.", {"field": "kind"})
  raw_payload = input_.get("payload")
  if raw_payload is None:
    raw_payload = existing["payload"] if existing and existing["kind"] == kind else {}
  parsed = parse_decision_payload(kind, raw_payload)
  if not parsed.ok:
    fields = ", ".join(i["field"] or "payload" for i in parsed.issues)
    raise MeetingError("CORPORATE_DECISION_PAYLOAD_INVALID", f"Beslutets uppgifter är inte giltiga: {fields}.", {"issues": parsed.issues})
  payload = parsed.payload
  await people.assert_parties_in_company(ctx.session, ctx.company_id, _payload_party_ids(payload))
  title = js_trim(input_.get("title") or "") or (existing["title"] if existing else "") or DECISION_KIND_LABELS_SV[kind]
  target = input_.get("item_number")
  if target is None and not existing:
    target = default_item_number(decisions)

  if dry_run:
    preview = {
      "corporate_meeting_id": meeting["id"],
      "corporate_decision_id": existing["id"] if existing else None,
      "item_number": existing["item_number"] if existing and target is None else target,
      "kind": kind,
      "kind_label": DECISION_KIND_LABELS_SV[kind],
      "title": title,
      "outcome": input_.get("outcome") or (existing["outcome"] if existing else "bifallen"),
      "payload": payload,
    }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  values: dict[str, Any] = {"kind": kind, "title": title, "payload": payload}
  values |= {key: js_trim(input_[key] or "") or None for key in ("text", "reservations") if key in input_}
  values |= {key: input_[key] for key in ("votes_for", "votes_against", "votes_abstained") if key in input_}
  if input_.get("outcome"):
    values["outcome"] = input_["outcome"]
  if existing:
    recorded_id = existing["id"]
    await repository.update_decision(ctx.session, ctx.company_id, recorded_id, **values)
  else:
    # Placed after every paragraph first; the renumbering below moves it to its place.
    last = min(len(decisions) + 1, 999)
    recorded_id = await repository.insert_decision(ctx.session, ctx.company_id, meeting["id"], item_number=last, **values, created_by=ctx.user_id)
  current = await repository.decisions(ctx.session, ctx.company_id, meeting["id"])
  numbers = renumber(current, recorded_id, target)
  await _write_numbers(ctx, current, numbers)
  warnings = await after_meeting_change(ctx, meeting["id"]) if meeting["status"] == "held" else []
  data = {"corporate_decision_id": recorded_id, "corporate_meeting_id": meeting["id"], "item_number": numbers[recorded_id], "kind": kind}
  return OperationOutcome(ok=True, data=data, created=existing is None, warnings=warnings)


@meeting_operation
async def delete_decision(ctx: OperationContext, meeting_id: str, decision_id: str) -> OperationOutcome:
  meeting = await _require_open(ctx, meeting_id)
  decisions = await repository.decisions(ctx.session, ctx.company_id, meeting["id"])
  rest = [d for d in decisions if d["id"] != decision_id]
  if len(rest) == len(decisions):
    raise MeetingError("CORPORATE_DECISION_NOT_FOUND")
  await repository.delete_decision(ctx.session, ctx.company_id, decision_id)
  await _write_numbers(ctx, rest, renumber(rest, None, None))
  if meeting["status"] == "held":
    await after_meeting_change(ctx, meeting["id"])
  return OperationOutcome(ok=True, data={"corporate_decision_id": decision_id})


# -- Hold and delete --


@meeting_operation
async def hold_meeting(ctx: OperationContext, meeting_id: str, *, dry_run: bool) -> OperationOutcome:
  """The meeting took place: status held, a board meeting takes its number (ABL 8:26), an årsstämma writes the AGM date to the
  årsredovisning, and the deadlines follow (minutes within two weeks, Bolagsverket notice for a board change). The decisions stay open
  until the minutes are signed; the elections change the roles when they are."""
  meeting = await _require_meeting(ctx, meeting_id)
  if meeting["status"] != "draft":
    raise MeetingError("CORPORATE_MEETING_ALREADY_HELD" if meeting["status"] == "held" else "CORPORATE_MEETING_LOCKED")
  if meeting["meeting_date"] > today_iso_stockholm():
    raise MeetingError("CORPORATE_MEETING_IN_FUTURE")
  decisions = await repository.decisions(ctx.session, ctx.company_id, meeting["id"])
  effects = await _effects(ctx, meeting, decisions)
  agm = agm_fields({**meeting, "status": "held"}, decisions)
  if dry_run:
    next_number = await repository.last_board_number(ctx.session, ctx.company_id) + 1 if meeting["organ"] == "styrelse" else None
    preview = {
      "corporate_meeting_id": meeting["id"],
      "kind_label": MEETING_KIND_LABELS_SV[meeting["kind"]],
      "meeting_date": meeting["meeting_date"],
      "sequence_number": next_number,
      "decisions": [{"item_number": d["item_number"], "title": d["title"], "outcome": d["outcome"]} for d in decisions],
      "role_changes_on_signing": [{"action": e["action"], "name": e["name"], "role": e["role"], "date": e["date"]} for e in effects["planned"]],
      "agm": {key: agm[key] for key in ("fiscal_period_id", "agm_date", "agm_disposition_outcome")} if agm else None,
    }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)
  held = await repository.update_meeting(ctx.session, ctx.company_id, meeting["id"], while_status="draft", status="held", held_at=datetime.now(UTC))
  if held is None:
    raise MeetingError("CORPORATE_MEETING_ALREADY_HELD")
  warnings = await after_meeting_change(ctx, meeting["id"])
  data = {
    "corporate_meeting_id": meeting["id"],
    "status": "held",
    "sequence_number": held["sequence_number"],
    "agm_recorded": agm is not None and not any(w["code"] == "AGM_NOT_RECORDED" for w in warnings),
  }
  return OperationOutcome(ok=True, data=data, warnings=warnings)


@meeting_operation
async def delete_meeting(ctx: OperationContext, meeting_id: str) -> OperationOutcome:
  """Delete a draft meeting with its decisions and deadlines. Held and signed minutes are kept."""
  meeting = await _require_meeting(ctx, meeting_id)
  if meeting["status"] != "draft" or not await repository.delete_draft_meeting(ctx.session, ctx.company_id, meeting["id"]):
    raise MeetingError("CORPORATE_MEETING_NOT_DRAFT")
  try:
    async with ctx.session.begin_nested():
      deadlines = await corporate_repository.deadlines_with_prefix(ctx.session, ctx.company_id, _deadline_prefix(meeting["id"]))
      await corporate_repository.delete_deadlines(ctx.session, ctx.company_id, [d["id"] for d in deadlines if not d["is_completed"]])
  except SQLAlchemyError as error:
    ctx.log.warning("[bolaget] meeting deadlines not removed", companyId=str(ctx.company_id), meetingId=meeting["id"], error=str(error))
  return OperationOutcome(ok=True, data={"corporate_meeting_id": meeting["id"]})


# -- One decision, for the capital events and the reporting --


class LoadedDecision(TypedDict):
  corporate_decision_id: str
  corporate_meeting_id: str
  meeting_kind: MeetingKind
  meeting_organ: MeetingOrgan
  meeting_date: str
  meeting_status: MeetingStatus
  # True once the minutes are signed: the decision is final and recorded.
  final: bool
  item_number: int
  kind: DecisionKind
  title: str
  outcome: DecisionOutcome
  # The validated terms of the kind; None when stored terms no longer validate.
  payload: dict[str, Any] | None
  fiscal_period_id: str | None


async def load_decision(ctx: OperationContext, decision_id: str) -> LoadedDecision | None:
  """One decision with its meeting, for the capital events (a dividend's per-share amount and betalningsdag, a nyemission's terms) and the
  reporting. None when it is not this company's."""
  decision = await repository.decision(ctx.session, ctx.company_id, decision_id)
  meeting = await repository.meeting(ctx.session, ctx.company_id, decision["meeting_id"]) if decision else None
  if not decision or not meeting:
    return None
  parsed = parse_decision_payload(decision["kind"], decision["payload"])
  return {
    "corporate_decision_id": decision["id"],
    "corporate_meeting_id": meeting["id"],
    "meeting_kind": meeting["kind"],
    "meeting_organ": meeting["organ"],
    "meeting_date": meeting["meeting_date"],
    "meeting_status": meeting["status"],
    "final": meeting["status"] == "signed",
    "item_number": decision["item_number"],
    "kind": decision["kind"],
    "title": decision["title"],
    "outcome": decision["outcome"],
    "payload": parsed.payload if parsed.ok else None,
    "fiscal_period_id": meeting["fiscal_period_id"],
  }
