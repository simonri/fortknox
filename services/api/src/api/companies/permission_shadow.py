"""The permission shadow (port of src/lib/permissions/shadow.ts and shadow-writer.ts, tenancy.api.08).

Stub (PLAN 4.10): tenancy owns the port; with_route_context's shadow observation (platform.delta.03) needs it.
"""

from collections.abc import Callable
from typing import Literal, NotRequired, TypedDict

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


class TodayOutcome(TypedDict):
  """What today's gates did with a request: allowed it, or refused it with a code."""

  outcome: Literal["allow", "stage", "deny"]
  code: NotRequired[str]
  by: NotRequired[Literal["gate", "handler"]]


type ShadowRecorder = Callable[[TodayOutcome], None]


def _noop(today: TodayOutcome) -> None:
  return None


def session_shadow(*, door: str, method: str, pathname: str, company_id: str, user_id: str, role: str | None) -> ShadowRecorder:
  """The recorder for one cookie-session request: call it once with what the route's gates did. It reads nothing and
  changes nothing. Stub: the no-op recorder the TS answers when the shadow is off or its check fails (sessionShadow
  never throws), until tenancy.api.08 ports decide() and the writer; tracked by its stubs.csv row."""
  return _noop


def reset_permission_shadow_for_tests() -> None:
  """Test-only: forget the dedupe window."""
  raise PortStub("src/lib/permissions/shadow.ts:resetPermissionShadowForTests")
