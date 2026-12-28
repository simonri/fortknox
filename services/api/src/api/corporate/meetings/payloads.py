"""The terms of each kind of decision, validated before a decision is stored (src/lib/bolaget/meetings/payloads.ts, corporate.api.02
part 3).

The roles an election fills are ported; parse_decision_payload is a stub for the minutes and the rules, which land before it."""

from dataclasses import dataclass, field
from typing import Any, Final

from api.common.port_stub import PortStub
from api.corporate.meetings.types import DecisionKind
from api.corporate.types import CompanyRoleKind

BOARD_ELECTION_ROLES: Final[tuple[CompanyRoleKind, ...]] = ("styrelseledamot", "styrelseordforande", "styrelsesuppleant")
AUDITOR_ELECTION_ROLES: Final[tuple[CompanyRoleKind, ...]] = ("revisor", "huvudansvarig_revisor", "revisorssuppleant")


@dataclass(frozen=True, slots=True)
class PayloadCheck:
  """`ok` with the validated terms, or the `issues` ({field, message}) that refuse them."""

  ok: bool
  payload: dict[str, Any] = field(default_factory=dict)
  issues: list[dict[str, str]] = field(default_factory=list)


def parse_decision_payload(kind: DecisionKind, payload: Any) -> PayloadCheck:
  """parseDecisionPayload: The payload of a kind, validated; defaults filled in, a nullish field not sent may be left out. Stub (PLAN
  4.10)."""
  raise PortStub("src/lib/bolaget/meetings/payloads.ts:parseDecisionPayload")
