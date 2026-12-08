"""What a person may do in a company: their role's preset, narrowed by overrides (port of
src/lib/permissions/presets.ts).

The presets reproduce today's role gates exactly, so no one gains or loses anything until an override row says so
(preset-equivalence.test.ts compares every dashboard write route's gate with them):
  - owner and admin: everything.
  - member: what requireWrite lets a non-viewer do, plus reading payroll and connecting agents; not members, settings
    or agents.autonomy, which only an owner or admin decides today (requireAdmin, the grant and invite routes).
  - viewer: reading, payroll included, and connecting agents (a viewer connects OAuth with read scopes:
    capScopesForRole in lib/auth/oauth-allowlist.ts).
  - invoicer: invoicing and connecting agents with the invoicing scopes (lib/auth/invoicer-role.ts).

Overrides only narrow, with one opt-in extra: agents.autonomy for a member. The owner always holds everything.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import TypeGuard

from api.common.shared_types import CompanyRole
from api.companies.member_permissions.catalog import PERMISSIONS, Permission

_ALL: tuple[Permission, ...] = PERMISSIONS

ROLE_PRESETS: Mapping[CompanyRole, tuple[Permission, ...]] = MappingProxyType(
  {
    "owner": _ALL,
    "admin": _ALL,
    "member": (
      "bookkeeping.read",
      "bookkeeping.write",
      "invoicing",
      "payments.prepare",
      "payroll.read",
      "payroll.write",
      "tax.prepare",
      "periods",
      "agents.connect",
    ),
    "viewer": ("bookkeeping.read", "payroll.read", "agents.connect"),
    "invoicer": ("invoicing", "agents.connect"),
  }
)

# The only permission an override may add, and the role it may be added to.
_OPT_IN_EXTRA_PERMISSION: Permission = "agents.autonomy"
_OPT_IN_EXTRA_ROLE: CompanyRole = "member"

# A person's override rows for one company: False takes a permission away, True adds the opt-in extra. Any other True
# is ignored: overrides never widen a preset.
type PermissionOverrides = Mapping[Permission, bool | None]


def _is_company_role(role: str) -> TypeGuard[CompanyRole]:
  return role in ROLE_PRESETS


def effective_person_permissions(role: str | None, overrides: PermissionOverrides | None = None) -> frozenset[Permission]:
  """The permissions a person holds in a company. An unknown or missing role holds nothing: an unrecognised privilege
  level never widens access."""
  if not role or not _is_company_role(role):
    return frozenset()
  if role == "owner":
    return frozenset(_ALL)
  held = set(ROLE_PRESETS[role])
  for permission, value in (overrides or {}).items():
    if value is False:
      held.discard(permission)
    elif value is True and permission == _OPT_IN_EXTRA_PERMISSION and role == _OPT_IN_EXTRA_ROLE:
      held.add(permission)
  return frozenset(held)


def preset_has(role: CompanyRole, permission: Permission) -> bool:
  """Does the role's preset, with no overrides, hold the permission?"""
  return permission in ROLE_PRESETS[role]
