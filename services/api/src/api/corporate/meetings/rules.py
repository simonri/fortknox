"""The rules of meetings (src/lib/bolaget/meetings/rules.ts, corporate.api.03).

What the minutes and the register effects (corporate.api.02) read is ported ahead: the shapes, is_stamma, plan_role_effects and
changing_effects. The justerare, the signers, the deadlines and the warnings are corporate.api.03's."""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypedDict

from api.common.dates import add_days_iso
from api.common.zod import js_trim
from api.corporate.meetings import payloads
from api.corporate.meetings.payloads import AUDITOR_ELECTION_ROLES, BOARD_ELECTION_ROLES
from api.corporate.meetings.types import DecisionKind, DecisionOutcome, MeetingKind
from api.corporate.roles import active_on
from api.corporate.types import CompanyRoleKind, PartyKind


class DecisionShape(TypedDict):
  id: str
  kind: DecisionKind
  outcome: DecisionOutcome
  payload: dict[str, Any]


class RoleShape(TypedDict):
  id: str
  party_id: str
  role: CompanyRoleKind
  valid_from: str | None
  valid_to: str | None
  # The person's name, to match an election by name when it names no party.
  name: str | None


def is_stamma(kind: MeetingKind) -> bool:
  return kind in ("arsstamma", "extra_stamma")


type JusterareState = Literal[
  "named",
  "not_needed_holds_all_shares",
  "not_needed_single_member_board",
  "covered_by_board_signatures",
  "missing",
  "not_applicable",
]


class RoleEffect(TypedDict):
  action: Literal["add", "end", "keep"]
  decision_id: str
  role: CompanyRoleKind
  party_id: str | None
  name: str
  kind: PartyKind
  org_number: str | None
  # add: the first day; end: the last day.
  date: str
  company_role_id: str | None


def _same_name(a: str | None, b: str | None) -> bool:
  return bool(a and b and js_trim(a).lower() == js_trim(b).lower())


def _replace_holders(
  decision_id: str, scope: Sequence[CompanyRoleKind], elected: Sequence[Mapping[str, Any]], active: Sequence[RoleShape], meeting_date: str
) -> list[RoleEffect]:
  """One adopted election: the elected {party_id, name, role, kind, org_number} instead of everyone who holds a role in `scope`."""
  effects: list[RoleEffect] = []
  last_day = add_days_iso(meeting_date, -1)
  matched: set[str] = set()
  for e in elected:
    party_id = e.get("party_id")
    holder = next(
      (
        r
        for r in active
        if r["role"] == e["role"] and r["id"] not in matched and (r["party_id"] == party_id if party_id else _same_name(r["name"], e["name"]))
      ),
      None,
    )
    if holder:
      matched.add(holder["id"])
    effects.append(
      {
        "action": "keep" if holder else "add",
        "decision_id": decision_id,
        "role": e["role"],
        "party_id": holder["party_id"] if holder else party_id,
        "name": e["name"],
        "kind": e.get("kind", "person"),
        "org_number": e.get("org_number"),
        "date": meeting_date,
        "company_role_id": holder["id"] if holder else None,
      }
    )
  for r in active:
    if r["role"] not in scope or r["id"] in matched:
      continue
    effects.append(
      {
        "action": "end",
        "decision_id": decision_id,
        "role": r["role"],
        "party_id": r["party_id"],
        "name": r["name"] or "",
        "kind": "person",
        "org_number": None,
        "date": max(r["valid_from"] or "", last_day),
        "company_role_id": r["id"],
      }
    )
  return effects


def plan_role_effects(decisions: Sequence[DecisionShape], roles: Sequence[RoleShape], meeting_date: str) -> list[RoleEffect]:
  """What adopted elections change in the roles on the meeting day: who is added from that day, whose role ends the day before, and who
  simply continues (re-elected). A rejected or tabled election changes nothing. A board election replaces the board (ledamöter,
  ordförande, suppleanter); an auditor election replaces the revisorer."""
  effects: list[RoleEffect] = []
  active = [r for r in roles if active_on(r, meeting_date)]
  for d in decisions:
    if d["outcome"] != "bifallen" or d["kind"] not in ("val_styrelse", "val_revisor"):
      continue
    parsed = payloads.parse_decision_payload(d["kind"], d["payload"])
    if not parsed.ok:
      continue
    if d["kind"] == "val_styrelse":
      effects += _replace_holders(d["id"], BOARD_ELECTION_ROLES, parsed.payload["members"], active, meeting_date)
    else:
      effects += _replace_holders(d["id"], AUDITOR_ELECTION_ROLES, parsed.payload["auditors"], active, meeting_date)
  return effects


def changing_effects(effects: Sequence[RoleEffect]) -> list[RoleEffect]:
  """The effects that change something (an add or an end)."""
  return [e for e in effects if e["action"] != "keep"]
