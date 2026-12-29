"""Decisions take effect in the registers (port of src/lib/bolaget/meetings/effects.ts): an adopted val_styrelse or val_revisor ends and
adds roles (company_roles) through the roles service, each row carrying the decision (source 'decision', decision_id; an ended row
details.ended_by_decision_id).

When: as the minutes are signed (by hand or when the BankID request completes), before the meeting turns signed. Until then the minutes
can still change, so the effects are a preview; the signed minutes are the record they rest on. The dates do not depend on that moment:
a new role starts on the meeting day and an ended one ends the day before, so the roles' history is the same whenever the justering
happens. Applying is idempotent: a re-run finds the new roles in office and plans nothing."""

from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.corporate import roles as company_roles
from api.corporate import service
from api.corporate.capital.values import warning
from api.corporate.meetings.rules import DecisionShape, RoleEffect, RoleShape, changing_effects, plan_role_effects
from api.corporate.meetings.types import MEETING_KIND_LABELS_SV
from api.corporate.types import ROLE_LABELS_SV


class AppliedRole(TypedDict):
  company_role_id: str
  decision_id: str
  party_id: str
  name: str
  role: str
  role_label: str
  date: str | None


class AppliedRoles(TypedDict):
  added: list[AppliedRole]
  ended: list[AppliedRole]


class RegisterEffectsView(TypedDict):
  # Adds and ends the adopted elections still make (before signing).
  planned: list[RoleEffect]
  # Who simply continues.
  kept: list[RoleEffect]
  # What the decisions already did to the roles.
  applied: AppliedRoles


def role_shapes(roles: Mapping[str, Any]) -> list[RoleShape]:
  """`roles`: the RolesView load_roles answers."""
  return [
    {
      "id": r["id"],
      "party_id": r["party_id"],
      "role": r["role"],
      "valid_from": r["valid_from"],
      "valid_to": r["valid_to"],
      "name": r["party"]["name"] if r["party"] else None,
    }
    for r in roles["roles"]
  ]


def register_effects_from(roles: Mapping[str, Any], decisions: Sequence[DecisionShape], meeting_date: str) -> RegisterEffectsView:
  """The planned and applied effects of a meeting's decisions on the roles."""
  effects = plan_role_effects(decisions, role_shapes(roles), meeting_date)
  ids = {d["id"] for d in decisions}
  applied: AppliedRoles = {"added": [], "ended": []}

  def row(r: Mapping[str, Any], decision_id: str, day: str | None) -> AppliedRole:
    return {
      "company_role_id": r["id"],
      "decision_id": decision_id,
      "party_id": r["party_id"],
      "name": r["party"]["name"] if r["party"] else "okänd",
      "role": r["role"],
      "role_label": ROLE_LABELS_SV[r["role"]],
      "date": day,
    }

  for r in roles["roles"]:
    if r["decision_id"] in ids:
      applied["added"].append(row(r, r["decision_id"], r["valid_from"]))
    ended_by = (r["details"] or {}).get("ended_by_decision_id")
    if isinstance(ended_by, str) and ended_by in ids:
      applied["ended"].append(row(r, ended_by, r["valid_to"]))
  return {"planned": changing_effects(effects), "kept": [e for e in effects if e["action"] == "keep"], "applied": applied}


def changes_roles(view: RegisterEffectsView) -> bool:
  """Whether the decisions change (or changed) who holds a role: what Bolagsverket must be told."""
  return bool(view["planned"] or view["applied"]["added"] or view["applied"]["ended"])


async def apply_register_effects(ctx: OperationContext, meeting: Mapping[str, Any], decisions: Sequence[DecisionShape]) -> OperationOutcome:
  """Apply the adopted elections to the roles; data {added, ended}, the ids of the roles. `meeting`: {id, kind, meeting_date}. Stops at
  the first refusal (the caller keeps the minutes unsigned, so a retry picks up where it stopped). A person already holding the role is a
  warning, not a failure."""
  added: list[str] = []
  ended: list[str] = []
  warnings: list[dict[str, str]] = []
  applied = OperationOutcome(ok=True, data={"added": added, "ended": ended}, warnings=warnings)
  if not any(d["outcome"] == "bifallen" and d["kind"] in ("val_styrelse", "val_revisor") for d in decisions):
    return applied
  plan = register_effects_from(await service.load_roles(ctx, meeting["meeting_date"]), decisions, meeting["meeting_date"])["planned"]
  reason = f"{MEETING_KIND_LABELS_SV[meeting['kind']]} {meeting['meeting_date']}"
  # Ends first: a member who moves from ledamot to ordförande leaves one row and gets the other.
  for e in (e for e in plan if e["action"] == "end"):
    end = {"company_role_id": e["company_role_id"], "valid_to": e["date"], "reason": reason, "decision_id": e["decision_id"]}
    outcome = await company_roles.end_company_role(ctx, end, dry_run=False)
    if outcome.ok:
      ended.append(outcome.data["company_role_id"])
    elif outcome.code != "COMPANY_ROLE_ALREADY_ENDED":
      return outcome
  for e in (e for e in plan if e["action"] == "add"):
    add = {
      "party": {"party_id": e["party_id"]} if e["party_id"] else {"name": e["name"], "kind": e["kind"], "org_number": e["org_number"]},
      "role": e["role"],
      "valid_from": e["date"],
      "source": "decision",
      "decision_id": e["decision_id"],
      "details": {"meeting_id": meeting["id"]},
    }
    outcome = await company_roles.add_company_role(ctx, add, dry_run=False)
    if outcome.ok:
      added.append(outcome.data["company_role_id"])
    elif outcome.code == "COMPANY_ROLE_DUPLICATE":
      warnings.append(
        warning(
          "COMPANY_ROLE_DUPLICATE",
          f"{e['name']} har redan rollen {ROLE_LABELS_SV[e['role']].lower()}; ingen ny rad lades till.",
          f"{e['name']} already holds the role {e['role']}; no new row was added.",
        )
      )
    else:
      return outcome
  return applied
