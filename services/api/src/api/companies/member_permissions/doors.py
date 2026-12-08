"""Doors: the permission each door of the product needs (port of src/lib/permissions/doors.ts).

Only the door class shape is here yet, ported early by tenancy.api.07 for decide(); the door tables and resolvers
(scope, operation, v1, pending type and session doors) are tenancy.api.08's.
"""

from dataclasses import dataclass
from typing import Literal

from api.companies.member_permissions.catalog import Permission

type DoorEffect = Literal["ledger", "record", "housekeeping", "read"]


@dataclass(frozen=True, slots=True)
class DoorClass:
  # What a person needs, and the permission whose mandate an agent acts at.
  permission: Permission
  effect: DoorEffect
  stageable: bool
  # A second permission that opens the same door: invoicing reads, which the bookkeeper and the invoicer both make.
  or_permission: Permission | None = None
