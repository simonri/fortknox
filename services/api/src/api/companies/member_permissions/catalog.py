"""Permissions (behörigheter): the one vocabulary for what a person, and an agent acting for a person, may do in a
company (port of src/lib/permissions/catalog.ts).

A person holds permissions from their role's preset, narrowed by overrides. An agent holds its sponsor's permissions
intersected with its own mandate per permission (never, propose, self). Every door names the permission it needs and
one pure function answers allow, stage, sign or deny.

Named "permission" because "capability" already means two other things here: paid entitlements
(api.companies.entitlements) and module surfaces (api.companies.modules.capabilities).

Pure data, no server imports: the menu, the settings sheet and every door may read it.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, TypeGuard, get_args

type Permission = Literal[
  "bookkeeping.read",
  "bookkeeping.write",
  "invoicing",
  "payments.prepare",
  "payroll.read",
  "payroll.write",
  "tax.prepare",
  "periods",
  "agents.connect",
  "agents.autonomy",
  "members",
  "settings",
]

PERMISSIONS: tuple[Permission, ...] = get_args(Permission.__value__)


@dataclass(frozen=True, slots=True)
class PermissionDefinition:
  id: Permission
  # next-intl key of the short label, in the `permissions` namespace of the web messages.
  label_key: str
  # next-intl key of the one-sentence description.
  description_key: str
  # May an agent ever hold it? Never for the permissions that change who may do what (members, agents.autonomy) or
  # the company itself (settings): a person decides those in the app.
  agent_may_hold: bool


def permission_message_key(permission: Permission) -> str:
  """The message key segment of a permission: next-intl reads dots as nesting, so 'bookkeeping.read' is
  'bookkeeping_read'."""
  return permission.replace(".", "_", 1)


def _define(permission_id: Permission, agent_may_hold: bool) -> PermissionDefinition:
  key = permission_message_key(permission_id)
  return PermissionDefinition(permission_id, f"permissions.{key}.label", f"permissions.{key}.description", agent_may_hold)


PERMISSION_CATALOG: Mapping[Permission, PermissionDefinition] = MappingProxyType(
  {
    "bookkeeping.read": _define("bookkeeping.read", True),
    "bookkeeping.write": _define("bookkeeping.write", True),
    "invoicing": _define("invoicing", True),
    "payments.prepare": _define("payments.prepare", True),
    "payroll.read": _define("payroll.read", True),
    "payroll.write": _define("payroll.write", True),
    "tax.prepare": _define("tax.prepare", True),
    "periods": _define("periods", True),
    "agents.connect": _define("agents.connect", True),
    "agents.autonomy": _define("agents.autonomy", False),
    "members": _define("members", False),
    "settings": _define("settings", False),
  }
)

_PERMISSION_SET: frozenset[str] = frozenset(PERMISSIONS)


def is_permission(value: str) -> TypeGuard[Permission]:
  return value in _PERMISSION_SET
