"""Where a key credential's approval of a staged operation came from (port of src/lib/suggestion-log/approval-door.ts).

- mcp_chat: the AI approved it itself. The server never sees the chat, so whether a person asked for it there is not known.
- mcp_view: a person clicked Godkänn in the approval view inside the AI client, attested by that client.

The other doors (the app, REST, a company grant) record none.
"""

from typing import Literal, get_args

type ApprovalDoor = Literal["mcp_chat", "mcp_view"]
APPROVAL_DOORS: tuple[ApprovalDoor, ...] = get_args(ApprovalDoor.__value__)


def approval_door_of(policy_version: str | None) -> ApprovalDoor | None:
  """The door a staged-approval policy_version records; None for any other policy, or one recorded without a door."""
  if not policy_version or not policy_version.startswith("staged-approval."):
    return None
  door = next((part.removeprefix("door=") for part in policy_version.split(";") if part.startswith("door=")), "")
  return next((known for known in APPROVAL_DOORS if known == door), None)
