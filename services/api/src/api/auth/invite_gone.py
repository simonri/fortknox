"""Why an invitation that is no longer pending cannot be accepted (port of src/lib/auth/invite-gone.ts).

GET /team/accept answers 410 with one of these as `reason`, and the invite page picks its sentence and the next step
from it.

- `used`: accepted, and the caller is not signed in, so it may be theirs.
- `used_other_account`: accepted, and the signed-in caller is not the member it made.
- `revoked`: withdrawn by the inviter.
- `expired`: its time ran out.
"""

from typing import Any, Literal, get_args

type InviteGoneReason = Literal["used", "used_other_account", "revoked", "expired"]

INVITE_GONE_REASONS: tuple[InviteGoneReason, ...] = get_args(InviteGoneReason.__value__)


def invite_gone_reason(body: Any) -> InviteGoneReason | None:
  """The `reason` of a 410 body, or None for an answer that carries none."""
  reason = body.get("reason") if isinstance(body, dict) else None
  return reason if reason in INVITE_GONE_REASONS else None
