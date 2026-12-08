"""decide(): the one answer to "may this principal use this door?", the same at every door (session routes, REST v1,
MCP tools, the in-app assistant and the approval commit seam). Port of src/lib/permissions/decide.ts.

  allow  the door does what it does (commits, stages, reads)
  stage  the write is staged for a person to approve instead of committed
  sign   a person must approve it in Fortknox (the approval link)
  deny   refused, with a reason code the agent can relay

A person needs the door's permission. An agent needs it three times over: the permission is one an agent may hold,
its sponsor holds it, and its mandate for it is not `never`. At `propose` an agent reads and keeps house freely, stages
ledger and register writes (or is refused where the door cannot stage) and never approves on its own. At `self` it
acts directly, and approves a high-risk operation only where a person set "high risk too" for that permission.

Pure: no I/O, no clock. The callers resolve the principal and the door.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from api.companies.member_permissions.catalog import PERMISSION_CATALOG, Permission
from api.companies.member_permissions.doors import DoorClass

type MandateLevel = Literal["never", "propose", "self"]
type DecideOutcome = Literal["allow", "stage", "sign", "deny"]
type DecideRisk = Literal["low", "medium", "high"]

type PermissionSet = Collection[Permission]


@dataclass(frozen=True, slots=True)
class PersonPrincipal:
  permissions: PermissionSet
  kind: Literal["person"] = "person"


@dataclass(frozen=True, slots=True)
class AgentPrincipal:
  # The sponsor's own permissions in the company, live: an agent never exceeds its person.
  sponsor_permissions: PermissionSet
  # The mandate per permission; a permission left out is `never`.
  levels: Mapping[Permission, MandateLevel]
  # "Gör själv, även hög risk": set by a person in the app, per permission.
  high_risk_too: Mapping[Permission, bool] = field(default_factory=dict)
  kind: Literal["agent"] = "agent"


type Principal = PersonPrincipal | AgentPrincipal


@dataclass(frozen=True, slots=True)
class DecideInput:
  principal: Principal
  door: DoorClass
  # `call`: use the door. `approve`: commit a staged operation of the door's kind.
  action: Literal["call", "approve"]
  # The staged operation's risk tier, for `approve`. Missing counts as high.
  risk: DecideRisk | None = None
  # The agent approving is the one that staged the operation.
  self_approval: bool = False
  # The operation type is approvable by a person in the web UI only (requiresWebApproval).
  web_only: bool = False


type DecideReason = Literal[
  "PERSON_HAS_PERMISSION",
  "PERMISSION_MISSING",
  "AGENT_NEVER_HOLDS",
  "SPONSOR_LACKS_PERMISSION",
  "MANDATE_NEVER",
  "MANDATE_SELF",
  "READ",
  "HOUSEKEEPING",
  "PROPOSE_STAGES",
  "STAGE_REQUIRED",
  "SELF_APPROVAL",
  "PROPOSE_NEEDS_PERSON",
  "WEB_ONLY",
  "HIGH_RISK_NEEDS_PERSON",
  "HIGH_RISK_TOO",
]


@dataclass(frozen=True, slots=True)
class Decision:
  outcome: DecideOutcome
  reason: DecideReason
  # The permission the answer was decided on (a door may accept two).
  permission: Permission


_LEVEL_RANK: Mapping[MandateLevel, int] = MappingProxyType({"never": 0, "propose": 1, "self": 2})


def _door_permissions(door: DoorClass) -> list[Permission]:
  """The door's permissions, its own first."""
  return [door.permission, door.or_permission] if door.or_permission else [door.permission]


def decide(decide_input: DecideInput) -> Decision:
  principal = decide_input.principal
  door = decide_input.door
  candidates = _door_permissions(door)

  def answer(outcome: DecideOutcome, reason: DecideReason, permission: Permission | None = None) -> Decision:
    return Decision(outcome, reason, permission if permission is not None else door.permission)

  if isinstance(principal, PersonPrincipal):
    held = next((p for p in candidates if p in principal.permissions), None)
    return answer("allow", "PERSON_HAS_PERMISSION", held) if held else answer("deny", "PERMISSION_MISSING")

  holdable = [p for p in candidates if PERMISSION_CATALOG[p].agent_may_hold]
  if not holdable:
    return answer("deny", "AGENT_NEVER_HOLDS")
  sponsored = [p for p in holdable if p in principal.sponsor_permissions]
  if not sponsored:
    return answer("deny", "SPONSOR_LACKS_PERMISSION", holdable[0])

  # The best mandate among the permissions that open the door; the door's own wins a tie.
  levels = principal.levels
  permission = sponsored[0]
  for p in sponsored:
    if _LEVEL_RANK[levels.get(p) or "never"] > _LEVEL_RANK[levels.get(permission) or "never"]:
      permission = p
  level = levels.get(permission) or "never"
  if level == "never":
    return answer("deny", "MANDATE_NEVER", permission)

  if decide_input.action == "call":
    if level == "self":
      return answer("allow", "MANDATE_SELF", permission)
    if door.effect == "read":
      return answer("allow", "READ", permission)
    if door.effect == "housekeeping":
      return answer("allow", "HOUSEKEEPING", permission)
    return answer("stage", "PROPOSE_STAGES", permission) if door.stageable else answer("deny", "STAGE_REQUIRED", permission)

  # Approving a staged operation.
  if decide_input.web_only:
    return answer("sign", "WEB_ONLY", permission)
  if level == "propose":
    return answer("deny", "SELF_APPROVAL", permission) if decide_input.self_approval else answer("sign", "PROPOSE_NEEDS_PERSON", permission)
  if (decide_input.risk or "high") != "high":
    return answer("allow", "MANDATE_SELF", permission)
  return (
    answer("allow", "HIGH_RISK_TOO", permission) if principal.high_risk_too.get(permission) is True else answer("sign", "HIGH_RISK_NEEDS_PERSON", permission)
  )
