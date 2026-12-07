"""How long a company or byrå-team invitation link is valid: the one definition of the invitation lifetime. Port of
src/lib/auth/invite-ttl.ts (auth.api.04), copied as an owner value by platform.delta.04 for the invitation mails
(RULINGS 1).

At the pin everything that enforces or states the lifetime reads it from here: the token expiry stamped on issue and
re-send, the invitation mails and the pre-auth invite cookie. 24 hours, down from 7 days: an invitation link is an
activation code, and CASA 1.1.2 requires those to expire after a short period. An expired invitation is not lost:
the inviter re-sends it from the members list, which issues a fresh link with a fresh expiry.
"""

INVITE_TTL_HOURS = 24

# The same lifetime in seconds: what a cookie `max-age` takes.
INVITE_TTL_SECONDS = INVITE_TTL_HOURS * 60 * 60
