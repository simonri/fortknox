"""Port of src/lib/email/__tests__/invite-templates.test.ts: the invitation mails state the real link lifetime.

That sentence used to carry its own number ("7 dagar") in five places, so the mail could promise more than
`expires_at` granted. It now prints the invitation lifetime itself (api.auth.invite_ttl, auth's owner value).
"""

import re

import pytest
from api.auth.invite_ttl import INVITE_TTL_HOURS
from api.mailer.invite_templates import (
  InviteEmailData,
  TeamInviteEmailData,
  generate_invite_email_html,
  generate_invite_email_text,
  generate_team_invite_email_html,
  generate_team_invite_email_text,
)

pytestmark = pytest.mark.usefixtures("accounted_branding")

COMPANY = InviteEmailData(company_name="Kund AB", inviter_email="sara@siffra.se", invite_url="https://app.example.test/invite/tok-1")
TEAM = TeamInviteEmailData(inviter_email="sara@siffra.se", invite_url="https://app.example.test/invite/tok-1")
BRANDED_TEAM = TeamInviteEmailData(inviter_email="sara@siffra.se", invite_url="https://app.example.test/invite/tok-1", app_name="Siffra")

MAILS = [
  pytest.param(lambda: generate_invite_email_html(COMPANY), id="company invite, html"),
  pytest.param(lambda: generate_invite_email_text(COMPANY), id="company invite, text"),
  pytest.param(lambda: generate_team_invite_email_html(TEAM), id="team invite, html"),
  pytest.param(lambda: generate_team_invite_email_text(TEAM), id="team invite, text"),
  pytest.param(lambda: generate_team_invite_email_html(BRANDED_TEAM), id="branded team invite, html"),
  pytest.param(lambda: generate_team_invite_email_text(BRANDED_TEAM), id="branded team invite, text"),
]


class TestInvitationMailsStateTheRealLinkLifetime:
  @pytest.mark.parametrize("render", MAILS)
  def test_states_the_lifetime(self, render) -> None:
    body = render()
    assert f"Länken är giltig i {INVITE_TTL_HOURS} timmar." in body
    assert re.search(r"giltig i \d+ dagar", body) is None

  def test_says_24_timmar_today(self) -> None:
    assert "Länken är giltig i 24 timmar." in generate_invite_email_text(COMPANY)
