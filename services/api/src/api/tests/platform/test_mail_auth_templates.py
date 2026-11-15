"""Port of src/lib/email/__tests__/auth-templates.test.ts. toMatchSnapshot() compares against the vitest snapshots,
copied verbatim into snapshots/auth_templates.json."""

import json
import re
from pathlib import Path

import pytest
from api.mailer.auth_templates import build_auth_email

SNAPSHOTS = json.loads((Path(__file__).parent / "snapshots" / "auth_templates.json").read_text())

URL_EXAMPLE = "https://app.siffra.se/auth/callback?token_hash=abc&type=recovery"
# In HTML the URL lands in an attribute and is entity-escaped.
URL_EXAMPLE_HTML = URL_EXAMPLE.replace("&", "&amp;")


class TestBuildAuthEmail:
  @pytest.mark.parametrize(
    ("action_type", "subject"),
    [
      ("signup", "Bekräfta din e-postadress"),
      ("recovery", "Återställ ditt lösenord"),
      ("magiclink", "Din inloggningslänk"),
      ("invite", "Du har blivit inbjuden"),
      ("email_change", "Bekräfta din nya e-postadress"),
      ("email_change_current", "Godkänn ändrad e-postadress"),
    ],
  )
  def test_renders_with_the_brand_app_name_and_action_link(self, action_type: str, subject: str) -> None:
    mail = build_auth_email(action_type=action_type, app_name="Siffra", action_url=URL_EXAMPLE)
    assert mail.subject == subject
    assert "Siffra" in mail.html
    assert URL_EXAMPLE_HTML in mail.html
    assert not re.search("accounted", mail.html, re.IGNORECASE)
    assert URL_EXAMPLE in mail.text
    assert not re.search("accounted", mail.text, re.IGNORECASE)

  def test_renders_the_platform_default_without_a_brand(self) -> None:
    mail = build_auth_email(action_type="recovery", app_name="Accounted", action_url="https://app.gnubok.se/auth/callback?token_hash=abc&type=recovery")
    assert "ACCOUNTED" in mail.html
    assert "https://app.gnubok.se/auth/callback" in mail.html
    assert mail.html == SNAPSHOTS["buildAuthEmail > renders the platform default without a brand 1"]
    assert mail.text == SNAPSHOTS["buildAuthEmail > renders the platform default without a brand 2"]

  def test_renders_the_branded_recovery_mail_snapshot(self) -> None:
    mail = build_auth_email(action_type="recovery", app_name="Siffra", action_url=URL_EXAMPLE)
    assert mail.html == SNAPSHOTS["buildAuthEmail > renders the branded recovery mail (snapshot) 1"]
    assert mail.text == SNAPSHOTS["buildAuthEmail > renders the branded recovery mail (snapshot) 2"]

  def test_tells_the_user_both_mails_must_be_clicked_for_an_email_change(self) -> None:
    for action_type in ("email_change", "email_change_current"):
      mail = build_auth_email(action_type=action_type, app_name="Siffra", action_url=URL_EXAMPLE)
      assert "två mail" in mail.text
      assert "länken i båda" in mail.text

  def test_renders_the_reauthentication_code_without_a_link(self) -> None:
    mail = build_auth_email(action_type="reauthentication", app_name="Siffra", otp_code="123456")
    assert mail.subject == "Din verifieringskod"
    assert "123456" in mail.html
    assert "<a href" not in mail.html
    assert "Kod: 123456" in mail.text

  def test_renders_the_bankid_signup_confirmation_with_the_ignore_and_stay_inactive_note(self) -> None:
    # Sent to whatever address the BankID holder typed, so the copy must say the account was opened with BankID and
    # that ignoring the mail leaves it inactive: a stranger must not be nudged into activating it.
    mail = build_auth_email(action_type="bankid_signup", app_name="Siffra", action_url="https://app.siffra.se/auth/callback?token_hash=abc&type=magiclink")
    assert mail.subject == "Bekräfta din e-postadress"
    assert "BankID" in mail.text
    assert "Siffra" in mail.text
    assert "förblir inaktivt" in mail.text
    assert "Bekräfta e-postadress: https://app.siffra.se/auth/callback?token_hash=abc&type=magiclink" in mail.text
    assert "type=magiclink" in mail.html
    assert not re.search("accounted", mail.html, re.IGNORECASE)

  def test_falls_back_to_a_generic_mail_for_unknown_action_types(self) -> None:
    mail = build_auth_email(action_type="some_future_type", app_name="Siffra", action_url=URL_EXAMPLE)
    assert mail.subject == "Bekräfta din åtgärd"
    assert URL_EXAMPLE_HTML in mail.html

  def test_escapes_html_in_the_app_name(self) -> None:
    mail = build_auth_email(action_type="recovery", app_name="<script>x</script>", action_url=URL_EXAMPLE)
    assert "<script>" not in mail.html
