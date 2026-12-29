"""A meeting as every door answers it (port of src/lib/bolaget/meetings/view.ts): the minutes with each paragraph's sentence, who
signs, the justering, the effects on the roles, the warnings and the signing state. Names only; never a personnummer, never an email
address (has_email says whether a signer can be mailed)."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, cast

from api.bookkeeping.fiscal_year_service import OperationContext
from api.corporate import people, service
from api.corporate.meetings import repository
from api.corporate.meetings.effects import register_effects_from
from api.corporate.meetings.minutes_text import MinutesTextContext, decision_text
from api.corporate.meetings.rules import (
  DecisionShape,
  amends_articles,
  board_after_election,
  is_stamma,
  justerare_state,
  kallelse_window,
  meeting_warnings,
  minutes_signers,
  voting_list_of,
)
from api.corporate.meetings.signing_sync import sync_meeting_signing
from api.corporate.meetings.store import load_decision_records, load_meeting_record, load_meeting_records, meeting_shape
from api.corporate.meetings.types import DECISION_KIND_LABELS_SV, MEETING_KIND_LABELS_SV, OUTCOME_LABELS_SV, MeetingRecord, VotingList
from api.corporate.types import BOARD_MEMBER_ROLES

_UNKNOWN = "okänd"


def meeting_title(m: Mapping[str, Any]) -> str:
  """`m`: {kind, organ, sequence_number, meeting_date}."""
  number = f" nr {m['sequence_number']}" if m["sequence_number"] else ""
  if m["kind"] == "styrelsemote":
    return f"Styrelsemöte{number}"
  if m["kind"] == "per_capsulam":
    return f"{'Styrelsebeslut' if m['organ'] == 'styrelse' else 'Stämmobeslut'} per capsulam{number}"
  return f"{MEETING_KIND_LABELS_SV[m['kind']]} {m['meeting_date']}"


def summary_of(m: MeetingRecord) -> dict[str, Any]:
  return {
    "corporate_meeting_id": m["id"],
    "kind": m["kind"],
    "kind_label": MEETING_KIND_LABELS_SV[m["kind"]],
    "organ": m["organ"],
    "title": meeting_title(m),
    "sequence_number": m["sequence_number"],
    "meeting_date": m["meeting_date"],
    "place": m["place"],
    "is_digital": m["is_digital"],
    "status": m["status"],
    "fiscal_period_id": m["fiscal_period_id"],
    "signing_pending": bool(m["signing_request_id"]) and m["status"] != "signed",
    "signed_at": m["signed_at"],
  }


async def list_meetings_view(ctx: OperationContext, filter_: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
  """The company's meetings, newest first, each in step with its signing request. `filter_`: {kind, fiscal_period_id}."""
  wanted = filter_ or {}
  records = await load_meeting_records(ctx.session, ctx.company_id, kind=wanted.get("kind"), fiscal_period_id=wanted.get("fiscal_period_id"))
  return [summary_of(await sync_meeting_signing(ctx, r) if r["signing_request_id"] and r["status"] == "held" else r) for r in records]


async def _signing_summary(ctx: OperationContext, request_id: str) -> dict[str, Any] | None:
  request = await repository.signing_request(ctx.session, ctx.company_id, request_id)
  if request is None:
    return None
  expired = request.status == "open" and request.expires_at <= datetime.now(UTC)
  return {
    "status": "expired" if expired else request.status,
    "expires_at": request.expires_at,
    "signers": await repository.signer_states(ctx.session, ctx.company_id, request_id),
  }


def _present(voting_list: VotingList | None) -> dict[str, Any] | None:
  if voting_list is None:
    return None
  present = [h for h in voting_list["holders"] if h["present"]]
  return {"holders": len(present), "shares": sum(h["shares"] for h in present), "votes": sum(h["votes"] for h in present)}


def _decision_view(d: Mapping[str, Any], text_context: MinutesTextContext) -> dict[str, Any]:
  """`text`: what a person wrote, None when the sentence is composed from the terms. `text_rendered`: the paragraph as the minutes
  print it."""
  return {
    "corporate_decision_id": d["id"],
    "item_number": d["item_number"],
    "kind": d["kind"],
    "kind_label": DECISION_KIND_LABELS_SV[d["kind"]],
    "title": d["title"],
    "text": d["text"],
    "text_rendered": decision_text(d, text_context),
    "payload": d["payload"],
    "outcome": d["outcome"],
    "outcome_label": OUTCOME_LABELS_SV[d["outcome"]],
    "votes_for": d["votes_for"],
    "votes_against": d["votes_against"],
    "votes_abstained": d["votes_abstained"],
    "reservations": d["reservations"],
  }


async def build_meeting_view(ctx: OperationContext, record: MeetingRecord) -> dict[str, Any]:
  """The full view of one meeting record, without following its signing request (get_meeting_view does that first)."""
  decisions = await load_decision_records(ctx.session, ctx.company_id, record["id"])
  shapes = cast(Sequence[DecisionShape], decisions)
  roles = await service.load_roles(ctx, record["meeting_date"])
  period_id = record["fiscal_period_id"]
  period = await repository.fiscal_period(ctx.session, ctx.company_id, period_id) if period_id else None
  shape = meeting_shape(record)
  board = [r for r in roles["roles"] if r["active"] and r["role"] in BOARD_MEMBER_ROLES]
  board_size = len({r["party_id"] for r in board})
  slots = minutes_signers(shape, board)
  chair_id, secretary_id, adjuster_ids = record["chair_party_id"], record["secretary_party_id"], record["adjuster_party_ids"]
  party_ids = [party_id for party_id in (chair_id, secretary_id, *adjuster_ids, *(s["party_id"] for s in slots)) if party_id]
  parties = await people.load_register_parties(ctx.session, ctx.company_id, party_ids)

  def person(party_id: str) -> dict[str, str]:
    party = parties.get(party_id)
    return {"party_id": party_id, "name": party["name"] if party else _UNKNOWN}

  def signer(slot: Mapping[str, Any]) -> dict[str, Any]:
    party = parties.get(slot["party_id"])
    return {**person(slot["party_id"]), "role_label": slot["role_label"], "has_email": bool(party and party["email"])}

  chair = person(chair_id) if chair_id else None
  secretary = person(secretary_id) if secretary_id else None
  adjusters = [person(party_id) for party_id in adjuster_ids]
  effects = register_effects_from(roles, shapes, record["meeting_date"])
  justering = justerare_state(shape, board_size)
  text_context: MinutesTextContext = {
    "kind": record["kind"],
    "organ": record["organ"],
    "meeting_date": record["meeting_date"],
    "kallelse_date": record["kallelse_date"],
    "kallelse_method": record["kallelse_method"],
    "chair_name": chair["name"] if chair else None,
    "secretary_name": secretary["name"] if secretary else None,
    "adjuster_names": [a["name"] for a in adjusters],
    "justering": justering,
    "fiscal_period": {"period_start": period["period_start"], "period_end": period["period_end"]} if period else None,
    "has_auditor": any(r["active"] and r["role"] in ("revisor", "huvudansvarig_revisor") for r in roles["roles"]),
  }
  voting_list = voting_list_of(record)
  window = kallelse_window(record["kind"], record["meeting_date"], amends_bolagsordning=amends_articles(decisions)) if is_stamma(record["kind"]) else None
  board_after = board_after_election([*effects["planned"], *effects["kept"]])
  return {
    **summary_of(record),
    "meeting_time": record["meeting_time"],
    "chair": chair,
    "secretary": secretary,
    "adjusters": adjusters,
    "kallelse_date": record["kallelse_date"],
    "kallelse_method": record["kallelse_method"],
    "kallelse_window": {"earliest": window["earliest"], "latest": window["latest"]} if window else None,
    "fiscal_period": text_context["fiscal_period"],
    "voting_list": voting_list,
    "present": _present(voting_list),
    "attendees": record["attendees"],
    "notes": record["notes"],
    "held_at": record["held_at"],
    "signature_names": record["signature_names"],
    "minutes_document_id": record["minutes_document_id"],
    "signed_document_id": record["signed_document_id"],
    "signing_request_id": record["signing_request_id"],
    "decisions": [_decision_view(d, text_context) for d in decisions],
    "justering": justering,
    "signers": [signer(s) for s in slots],
    "register_effects": effects,
    "warnings": meeting_warnings(shape, decisions, board_size=board_size, board_after=board_after),
    "signing": await _signing_summary(ctx, record["signing_request_id"]) if record["signing_request_id"] else None,
  }


async def get_meeting_view(ctx: OperationContext, meeting_id: str) -> dict[str, Any] | None:
  """One meeting, in step with its signing request; None when it is not the company's."""
  record = await load_meeting_record(ctx.session, ctx.company_id, meeting_id)
  return await build_meeting_view(ctx, await sync_meeting_signing(ctx, record)) if record else None
