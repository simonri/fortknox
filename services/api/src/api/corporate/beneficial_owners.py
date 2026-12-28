"""Verkliga huvudmän (LRVH 2017:631), derived from the aktiebok (port of src/lib/bolaget/beneficial-owners.ts).

The proposal: every natural person holding MORE than 25 % of the votes (LRVH 1:3); a company holding more than 25 % is listed for
the person to investigate who controls it (indirect ownership), never turned into a person by us. Close family holdings counted
together (1:5) and control by agreement (1:3-4) are questions only the company can answer: the person confirms them, and the
confirmation is the LRVH 2:1 record (date, basis, conclusion, who), kept append-only. A confirmed set that differs from the one
before raises a deadline to file the change with Bolagsverket "utan dröjsmål" (2:3) through its e-service (there is no API)."""

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Any, Final, Literal, TypedDict, get_args

from sqlalchemy.exc import DBAPIError

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_error_message, pg_value
from api.common.dates import today_iso_stockholm
from api.common.js_json import js_number
from api.common.zod import js_trim
from api.corporate import people, repository, share_register
from api.corporate.capital.values import uuid_or_none
from api.corporate.errors import bolaget_failure
from api.corporate.roles import active_on, day_before
from api.corporate.types import PartyKind, RegisterParty
from api.money import Number, to_double

# Bolagsverket's e-service for verkliga huvudmän (not on verksamt.se).
BENEFICIAL_OWNER_FILING_URL: Final = "https://bolagsverket.se/sjalvservice/etjanster/verklighuvudman/anmalverklighuvudman.3083.html"

type BoControlKind = Literal["votes", "indirect", "agreement", "board_appointment", "other"]
BO_CONTROL_KINDS: Final[tuple[BoControlKind, ...]] = get_args(BoControlKind.__value__)
type BoConclusion = Literal["owners_identified", "no_beneficial_owner"]


class BoCandidate(TypedDict):
  party_id: str
  name: str
  kind: PartyKind
  votes_pct: Number
  capital_pct: Number
  # A sentence for the record: "60 % av rösterna och 60 % av kapitalet genom eget ägande."
  extent: str


class BoProposal(TypedDict):
  as_of: str
  # Natural persons with more than 25 % of the votes.
  owners: list[BoCandidate]
  # Companies with more than 25 % of the votes: who controls them must be found out.
  indirect: list[BoCandidate]
  conclusion: BoConclusion


def _pct_text(n: Number) -> str:
  return js_number(to_double(n)).replace(".", ",")


def propose_beneficial_owners(summary: Mapping[str, Any], parties: Mapping[str, RegisterParty], as_of: str) -> BoProposal:
  """The proposal from the holdings on a date (register_state.summarize_holdings)."""
  owners: list[BoCandidate] = []
  indirect: list[BoCandidate] = []
  for h in summary["holders"]:
    # More than a quarter, compared exactly: 25,00 % is not enough.
    if not (summary["total_votes"] > 0 and h["votes"] * 4 > summary["total_votes"]):
      continue
    party = parties.get(h["party_id"])
    candidate: BoCandidate = {
      "party_id": h["party_id"],
      "name": party["name"] if party else "Okänd",
      "kind": party["kind"] if party else "person",
      "votes_pct": h["votes_pct"],
      "capital_pct": h["capital_pct"],
      "extent": f"{_pct_text(h['votes_pct'])} % av rösterna och {_pct_text(h['capital_pct'])} % av kapitalet genom eget ägande.",
    }
    (indirect if candidate["kind"] == "company" else owners).append(candidate)
  return {"as_of": as_of, "owners": owners, "indirect": indirect, "conclusion": "owners_identified" if owners else "no_beneficial_owner"}


async def load_bo_assessments(ctx: OperationContext, limit: int = 20) -> list[dict[str, Any]]:
  return await repository.beneficial_owner_assessments(ctx.session, ctx.company_id, limit)


def beneficial_owner_reminder_key(assessment_id: str) -> str:
  """The reminder a changed assessment files (confirm_beneficial_owners) carries this key."""
  return f"bolaget:verklig-huvudman:{assessment_id}"


async def with_filed(ctx: OperationContext, assessments: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """`filed` on the changed assessments: whether their reminder is done, that is the person filed the change with Bolagsverket and
  said so on the deadline (or, for a company set up from a formation, it was filed with the registration)."""

  def key(assessment: Mapping[str, Any]) -> str:
    return beneficial_owner_reminder_key(assessment["beneficial_owner_assessment_id"])

  keys = [key(a) for a in assessments if a["changed"]]
  if not keys:
    return [dict(a) for a in assessments]
  filed = await repository.completed_source_keys(ctx.session, ctx.company_id, keys)
  return [{**a, "filed": key(a) in filed} if a["changed"] else dict(a) for a in assessments]


async def load_beneficial_owner_view(ctx: OperationContext, as_of: str | None = None) -> dict[str, Any]:
  """The proposal, the confirmed set in force on as_of and the record of earlier assessments. `differs`: the proposal names other
  persons than the confirmed set, so a new assessment is due."""
  register = await share_register.load_share_register_data(ctx, as_of)
  proposal = propose_beneficial_owners(register["summary"], register["parties"], register["as_of"])
  roles = await repository.beneficial_owner_roles(ctx.session, ctx.company_id)
  assessments = await load_bo_assessments(ctx)
  active = [r for r in roles if active_on(r, register["as_of"])]
  names = await people.load_register_parties(ctx.session, ctx.company_id, [r["party_id"] for r in active])
  confirmed = []
  for r in active:
    party, extent = names.get(r["party_id"]), (r["details"] or {}).get("extent")
    confirmed.append(
      {
        "company_role_id": r["id"],
        "party_id": r["party_id"],
        "name": party["name"] if party else "Okänd",
        "extent": extent if isinstance(extent, str) else None,
        "valid_from": r["valid_from"],
      }
    )
  proposed, current = {o["party_id"] for o in proposal["owners"]}, {c["party_id"] for c in confirmed}
  return {
    "proposal": proposal,
    "confirmed": confirmed,
    "assessments": await with_filed(ctx, assessments),
    "differs": proposed != current or (not assessments and register["summary"]["total_shares"] > 0),
    "filing_url": BENEFICIAL_OWNER_FILING_URL,
  }


async def confirm_beneficial_owners(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """Record an assessment: the LRVH 2:1 record, the verklig_huvudman roles brought in line with it, and, when the set changed, a
  deadline to file the change with Bolagsverket.

  `input_`: {assessed_on, conclusion, owners [{party_id, extent, control}], basis, family_aggregation_checked, family_note,
  control_agreements, control_note}."""
  try:
    async with ctx.session.begin_nested():
      return await _confirm(ctx, input_, dry_run=dry_run)
  except Exception as e:
    return bolaget_failure(e)


async def _confirm(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  today = today_iso_stockholm()
  assessed_on: str = input_["assessed_on"]
  if assessed_on > today:
    return OperationOutcome(ok=False, code="BOLAGET_DATES_INVALID")
  owner_ids = list(dict.fromkeys(o["party_id"] for o in input_["owners"]))
  if (input_["conclusion"] == "owners_identified") != bool(owner_ids):
    return OperationOutcome(ok=False, code="BENEFICIAL_OWNER_INVALID")

  register = await share_register.load_share_register_data(ctx, assessed_on)
  parties = await people.load_register_parties(ctx.session, ctx.company_id, owner_ids)
  for party_id in owner_ids:
    party = parties.get(party_id)
    if party is None:
      return OperationOutcome(ok=False, code="BOLAGET_PARTY_NOT_FOUND")
    # A verklig huvudman is always a natural person (LRVH 1:2).
    if party["kind"] != "person":
      message = f"{party['name']} är ett företag. En verklig huvudman är alltid en fysisk person."
      return OperationOutcome(ok=False, code="BENEFICIAL_OWNER_INVALID", message_sv=message)
  holders = {h["party_id"]: h for h in register["summary"]["holders"]}
  proposal = propose_beneficial_owners(register["summary"], register["parties"], register["as_of"])
  extents = {o["party_id"]: o["extent"] for o in proposal["owners"]}
  owners: list[dict[str, Any]] = []
  for o in input_["owners"]:
    holder = holders.get(o["party_id"])
    owners.append(
      {
        "party_id": o["party_id"],
        "name": parties[o["party_id"]]["name"],
        "extent": js_trim(o.get("extent") or "") or extents.get(o["party_id"]) or None,
        "control": o.get("control") or ("votes" if holder else "other"),
        "votes_pct": pg_value(holder["votes_pct"]) if holder else None,
        "capital_pct": pg_value(holder["capital_pct"]) if holder else None,
      }
    )

  open_roles = [r for r in await repository.beneficial_owner_roles(ctx.session, ctx.company_id) if r["valid_to"] is None]
  before = {r["party_id"] for r in open_roles}
  changed = before != set(owner_ids)
  to_end = [r for r in open_roles if r["party_id"] not in owner_ids]
  to_add = [party_id for party_id in owner_ids if party_id not in before]
  basis = js_trim(input_.get("basis") or "") or f"Aktieboken per {assessed_on}"

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "assessed_on": assessed_on,
        "conclusion": input_["conclusion"],
        "basis": basis,
        "owners": [{"party_id": o["party_id"], "name": o["name"], "extent": o["extent"]} for o in owners],
        "family_aggregation_checked": input_["family_aggregation_checked"],
        "control_agreements": input_["control_agreements"],
        "ends": [r["party_id"] for r in to_end],
        "adds": to_add,
        "changed": changed,
        "files_with_bolagsverket": changed,
      },
    )

  assessment_id = await repository.insert_beneficial_owner_assessment(
    ctx.session,
    ctx.company_id,
    assessed_on=date.fromisoformat(assessed_on),
    basis=basis,
    conclusion=input_["conclusion"],
    owners=owners,
    family_aggregation_checked=input_["family_aggregation_checked"],
    family_note=js_trim(input_.get("family_note") or "") or None,
    control_agreements=input_["control_agreements"],
    control_note=js_trim(input_.get("control_note") or "") or None,
    changed=changed,
    assessed_by=ctx.user_id,
  )
  for r in to_end:
    end = r["valid_from"] if r["valid_from"] and r["valid_from"] >= assessed_on else day_before(assessed_on)
    details = {**(r["details"] or {}), "ended_by_assessment_id": assessment_id}
    await repository.end_role(ctx.session, ctx.company_id, r["id"], valid_to=date.fromisoformat(end), details=details)
  added: list[str] = []
  for party_id in to_add:
    owner = next(o for o in owners if o["party_id"] == party_id)
    details = {key: owner[key] for key in ("extent", "control", "votes_pct", "capital_pct")} | {"assessment_id": assessment_id}
    added.append(
      await repository.insert_beneficial_owner_role(
        ctx.session,
        ctx.company_id,
        party_id=uuid_or_none(party_id),
        valid_from=date.fromisoformat(assessed_on),
        details=details,
        created_by=ctx.user_id,
      )
    )
  source_key = beneficial_owner_reminder_key(assessment_id) if changed else None
  if source_key:
    await _remind_to_file(ctx, source_key, assessed_on, today)
  return OperationOutcome(
    ok=True,
    data={
      "beneficial_owner_assessment_id": assessment_id,
      "changed": changed,
      "ended_role_ids": [r["id"] for r in to_end],
      "added_role_ids": added,
      "deadline_source_key": source_key,
      "filing_url": BENEFICIAL_OWNER_FILING_URL,
    },
    created=True,
  )


async def _remind_to_file(ctx: OperationContext, source_key: str, assessed_on: str, today: str) -> None:
  """The record stands without the reminder: a failed write is logged."""
  try:
    async with ctx.session.begin_nested():
      await repository.insert_deadline(
        ctx.session,
        ctx.company_id,
        title="Anmäl verklig huvudman till Bolagsverket",
        due_date=date.fromisoformat(max(assessed_on, today)),
        priority="important",
        status="action_needed",
        status_changed_at=datetime.now(UTC),
        notes=f"Uppgifterna om verkliga huvudmän ändrades vid utredningen {assessed_on}. "
        + "Ändringen ska anmälas till Bolagsverket utan dröjsmål (2 kap. 3 § lagen om registrering av verkliga huvudmän). "
        + f"En behörig företrädare anmäler i Bolagsverkets e-tjänst: {BENEFICIAL_OWNER_FILING_URL}",
        reminder_offsets=[7, 1, 0],
        source_key=source_key,
      )
  except DBAPIError as e:
    ctx.log.warning("[bolaget] beneficial owner deadline insert failed", companyId=str(ctx.company_id), error=pg_error_message(e))
