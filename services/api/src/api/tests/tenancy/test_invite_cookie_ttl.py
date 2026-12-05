"""The drift guard of src/app/invite/[token]/__tests__/invite-cookie.test.ts ("lives exactly as long as the invitation
it carries"), on the API side of the split.

Accounted's test read the real lifetime back out of getInviteExpiry() and compared it with the max-age the invite page
writes. The lifetime the server stamps lives in the API (api.auth.invite_tokens) and the page in apps/web, so this
reads INVITE_TTL_HOURS from apps/web/src/lib/auth/invite-ttl.ts (the page's cookie is INVITE_TTL_SECONDS, which the web
half of the file, apps/web/src/routes/invite/-invite-cookie.test.ts, checks) and compares it with get_invite_expiry().

At the pin the lifetime is 24 hours on both sides. The invite page is at the pin (tenancy.delta.03) but
get_invite_expiry still stamps 7 days until auth.delta.02 brings src/lib/auth/invite-tokens.ts (and the invitation
mails) to the pin, so the drift case is a strict xfail until then: the cookie is shorter than the invitation, never
longer, meanwhile.
"""

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from api.auth.invite_tokens import get_invite_expiry

WEB = Path(__file__).resolve().parents[6] / "apps" / "web" / "src"
INVITE_TTL = WEB / "lib" / "auth" / "invite-ttl.ts"
PAGE = WEB / "routes" / "invite" / "$token.tsx"


def _shared_ttl_seconds() -> int:
  source = INVITE_TTL.read_text(encoding="utf-8")
  hours = re.search(r"^export const INVITE_TTL_HOURS = (\d+);", source, re.MULTILINE)
  assert hours is not None, "INVITE_TTL_HOURS is not declared as a number"
  assert re.search(r"^export const INVITE_TTL_SECONDS = INVITE_TTL_HOURS \* 60 \* 60;", source, re.MULTILINE)
  return int(hours.group(1)) * 60 * 60


def _server_ttl_seconds() -> float:
  # Pinned to a date well clear of any DST transition, as the TS test pinned its fake clock.
  now = datetime(2026, 6, 10, 17, 0, tzinfo=UTC)
  return (get_invite_expiry(now) - now).total_seconds()


def test_the_page_cookie_takes_the_shared_invitation_lifetime() -> None:
  source = PAGE.read_text(encoding="utf-8")
  assert re.search(r"^const INVITE_COOKIE_MAX_AGE_SECONDS = INVITE_TTL_SECONDS;", source, re.MULTILINE)
  assert _shared_ttl_seconds() == 24 * 60 * 60


def test_the_invite_cookie_never_outlives_the_invitation() -> None:
  assert _shared_ttl_seconds() <= _server_ttl_seconds()


@pytest.mark.xfail(strict=True, reason="auth.delta.02 brings get_invite_expiry to INVITE_TTL_HOURS (24 hours)")
def test_the_invite_cookie_lives_exactly_as_long_as_the_invitation_it_carries() -> None:
  assert _server_ttl_seconds() == _shared_ttl_seconds()
