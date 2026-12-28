"""How a decision receipt's policy_version names the grant that let a posting through (from src/lib/grants/types.ts; the grant
schemas come with agent.api.17)."""

import re
from dataclasses import dataclass

_GRANT_POLICY = re.compile(r"grant\.[0-9]+;grant_id=([0-9a-f-]{36});grant_version=([0-9]+)", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True, slots=True)
class GrantPolicyVersion:
  grant_id: str
  grant_version: int


def parse_grant_policy_version(policy: str | None) -> GrantPolicyVersion | None:
  """parseGrantPolicyVersion: the grant a receipt's policy_version names, None for any other policy."""
  match = _GRANT_POLICY.fullmatch(policy or "")
  return GrantPolicyVersion(match[1].lower(), int(match[2])) if match else None
