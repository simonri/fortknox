"""How long a company or byrå-team invitation link is valid: the one definition of the invitation lifetime (port of
src/lib/auth/invite-ttl.ts, ported early by auth.delta.01).

24 hours, down from 7 days: an invitation link is an activation code, and CASA 1.1.2 requires those to expire after a
short period. An expired invitation is not lost: the inviter re-sends it from the members list, which issues a fresh
link with a fresh expiry.
"""

INVITE_TTL_HOURS = 24

# The same lifetime in seconds: what a cookie `max-age` takes.
INVITE_TTL_SECONDS = INVITE_TTL_HOURS * 60 * 60
