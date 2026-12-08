"""derive_mandate(): the mandate an existing API key acts at, read from what the key is today, so that a key moved onto
mandates keeps today's behaviour (port of src/lib/permissions/mandate.ts).

No mandate rows exist yet. The permission shadow (shadow.py) runs every agent's decide() on this derivation, so the
shadow log also tests it; the wave that writes real mandate rows writes what this function answers.

  - A write scope gives its door's permission (SCOPE_DOORS):
      manual or service-account key: `self` with "high risk too", since it commits directly today;
      OAuth key holding pending_operations:approve: `self`, since it may approve what it stages;
      OAuth key without it: `propose`, since it only stages.
  - A read scope gives its door's permission, and the door's second permission (invoicing reads), at `propose`: the
    lowest level that reads. Its writes stay with the write scopes.
  - A company the key was given read-only access to (api_key_companies.access = 'read') gets nothing from write scopes.
  - A permission no agent may hold (members, settings, agents.autonomy) is never given: decide() refuses it whatever
    the mandate says.

Pure: no I/O.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from api.api_keys.scope_catalog import scope_kind
from api.companies.member_permissions.catalog import PERMISSION_CATALOG, Permission
from api.companies.member_permissions.decide import MandateLevel
from api.companies.member_permissions.doors import SCOPE_DOORS, is_api_key_scope

# How a key came to be: a person's manual key, an OAuth connector's key, or a service account's key.
type AgentKeyKind = Literal["manual", "oauth", "service_account"]


@dataclass(frozen=True, slots=True)
class MandateKey:
  kind: AgentKeyKind
  # The key's scopes; unknown values are ignored.
  scopes: Sequence[str]
  # The key's access to the company in question; 'read' when the connection was given read-only access there.
  company_access: Literal["read", "write"] | None = None


@dataclass(frozen=True, slots=True)
class DerivedMandate:
  levels: dict[Permission, MandateLevel] = field(default_factory=dict)
  high_risk_too: dict[Permission, bool] = field(default_factory=dict)


_RANK = MappingProxyType({"never": 0, "propose": 1, "self": 2})


def derive_mandate(key: MandateKey) -> DerivedMandate:
  levels: dict[Permission, MandateLevel] = {}
  high_risk_too: dict[Permission, bool] = {}
  can_approve = "pending_operations:approve" in key.scopes
  write_level: MandateLevel = ("self" if can_approve else "propose") if key.kind == "oauth" else "self"
  commits_directly = key.kind != "oauth"

  def give(permission: Permission, level: MandateLevel) -> None:
    if not PERMISSION_CATALOG[permission].agent_may_hold:
      return
    if _RANK[level] > _RANK[levels.get(permission, "never")]:
      levels[permission] = level

  for scope in key.scopes:
    if not is_api_key_scope(scope):
      continue
    door = SCOPE_DOORS.get(scope)
    if not door:
      continue
    if scope_kind(scope) == "read":
      give(door.permission, "propose")
      if door.or_permission:
        give(door.or_permission, "propose")
      continue
    if key.company_access == "read":
      continue
    give(door.permission, write_level)
    if commits_directly and PERMISSION_CATALOG[door.permission].agent_may_hold:
      high_risk_too[door.permission] = True
  return DerivedMandate(levels, high_risk_too)
