"""The drift guard of src/app/invite/[token]/__tests__/invite-cookie.test.ts ("lives exactly as long as the invitation
it carries"), on the API side of the split.

Accounted's test read the real TTL back out of getInviteExpiry() and compared it with the max-age the invite page
writes. The TTL now lives in the API (api.auth.invite_tokens) and the page in apps/web, so this reads the page's
INVITE_COOKIE_MAX_AGE_SECONDS from its source and compares it with get_invite_expiry(); the web half of the file
(apps/web/src/routes/invite/-invite-cookie.test.ts) checks every cookie write uses that constant.
"""

import re
from datetime import UTC, datetime
from pathlib import Path

from api.auth.invite_tokens import get_invite_expiry
from api.auth.invite_ttl import INVITE_TTL_SECONDS

PAGE = Path(__file__).resolve().parents[6] / "apps" / "web" / "src" / "routes" / "invite" / "$token.tsx"


def _page_max_age() -> int:
  source = PAGE.read_text(encoding="utf-8")
  match = re.search(r"^const INVITE_COOKIE_MAX_AGE_SECONDS = ([\d\s*]+);", source, re.MULTILINE)
  assert match is not None, "INVITE_COOKIE_MAX_AGE_SECONDS is not declared as a product of numbers"
  product = 1
  for part in match.group(1).split("*"):
    product *= int(part.strip())
  return product


def test_the_invite_cookie_lives_exactly_as_long_as_the_invitation_it_carries() -> None:
  # Pinned to a date well clear of any DST transition, as the TS test pinned its fake clock.
  now = datetime(2026, 6, 10, 17, 0, tzinfo=UTC)
  ttl = (get_invite_expiry(now) - now).total_seconds()
  assert ttl == INVITE_TTL_SECONDS  # sanity: get_invite_expiry() really is the invitation lifetime (24 hours)
  assert _page_max_age() == ttl
