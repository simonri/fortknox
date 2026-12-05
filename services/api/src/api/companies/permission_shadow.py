"""The permission shadow (port of src/lib/permissions/shadow.ts and shadow-writer.ts, tenancy.api.08).

Stub (PLAN 4.10): tenancy owns the port; with_route_context's shadow observation (platform.delta.03) needs it.
"""

from typing import Literal, TypedDict

from api.common.port_stub import PortStub


class ShadowRow(TypedDict):
  """One row of permission_shadow_log: ids and codes only, never a request body or a name."""

  company_id: str
  user_id: str
  agent_identity_id: str | None
  api_key_id: str | None
  principal_kind: Literal["person", "agent", "assistant"]
  door: str
  method: str | None
  today_outcome: Literal["allow", "stage", "deny"]
  today_code: str | None
  decide_outcome: Literal["allow", "stage", "sign", "deny"]
  decide_reason: str
  permission: str
  expected: bool
  expected_reason: str | None


async def insert_shadow_row(row: ShadowRow) -> None:
  raise PortStub("src/lib/permissions/shadow-writer.ts:insertShadowRow")


def reset_permission_shadow_for_tests() -> None:
  """Test-only: forget the dedupe window."""
  raise PortStub("src/lib/permissions/shadow.ts:resetPermissionShadowForTests")
