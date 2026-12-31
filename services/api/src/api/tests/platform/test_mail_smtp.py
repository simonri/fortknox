"""api.mailer.smtp: the SMTP email service (PLAN 4.6), after Accounted's smtp-service.test.ts.

aiosmtplib.send is patched; each case asserts the message it was handed and the connection arguments.
"""

from email.message import EmailMessage
from typing import Any

import pytest
from api.mailer import smtp
from api.mailer.service import EmailAttachment, EmailFrom, SendEmailOptions
from api.mailer.smtp import SmtpEmailService, build_smtp_from_header, read_smtp_settings
from api.settings import Environment, settings
from pytest_mock import MockerFixture

pytestmark = pytest.mark.asyncio


class Relay:
  def __init__(self) -> None:
    self.calls: list[tuple[EmailMessage, dict[str, Any]]] = []
    self.failures: list[Exception] = []

  async def send(self, message: EmailMessage, **kwargs: Any) -> tuple[dict[str, Any], str]:
    self.calls.append((message, kwargs))
    if self.failures:
      raise self.failures.pop(0)
    return {}, "OK"

  def from_(self, i: int) -> str:
    return str(self.calls[i][0]["From"])


@pytest.fixture
def relay(mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch) -> Relay:
  r = Relay()
  mocker.patch.object(smtp.aiosmtplib, "send", side_effect=r.send)
  for name, value in {
    "SMTP_HOST": "smtp.example.se",
    "SMTP_PORT": 587,
    "SMTP_USERNAME": "",
    "SMTP_PASSWORD": "",
    "SMTP_USE_TLS": False,
    "SMTP_REQUIRE_TLS": True,
    "SMTP_TLS_REJECT_UNAUTHORIZED": True,
    "MAIL_FROM": '"Fortknox, evil" <faktura@example.se>',
  }.items():
    monkeypatch.setattr(settings, name, value)
  return r


def _send(**kwargs: Any) -> SendEmailOptions:
  return SendEmailOptions(**{"to": "a@b.se", "subject": "s", "html": "<p/>", **kwargs})


class TestReadSmtpSettings:
  async def test_is_none_without_host_or_from_address(self, relay: Relay, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", "")
    assert read_smtp_settings() is None
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.se")
    monkeypatch.setattr(settings, "MAIL_FROM", "Fortknox")
    assert read_smtp_settings() is None

  async def test_defaults_to_starttls_on_587_and_implicit_tls_on_465(self, relay: Relay, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SMTP_PORT", 0)
    smtp_settings = read_smtp_settings()
    assert smtp_settings is not None
    assert (smtp_settings.port, smtp_settings.secure, smtp_settings.reject_unauthorized, smtp_settings.require_tls) == (587, False, True, True)
    assert smtp_settings.user is None
    monkeypatch.setattr(settings, "SMTP_USE_TLS", True)
    assert read_smtp_settings().port == 465  # type: ignore[union-attr]
    monkeypatch.setattr(settings, "SMTP_PORT", 2525)
    assert read_smtp_settings().port == 2525  # type: ignore[union-attr]

  async def test_reads_credentials_and_the_tls_overrides(self, relay: Relay, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {"SMTP_USERNAME": "relay", "SMTP_PASSWORD": "s3cret", "SMTP_TLS_REJECT_UNAUTHORIZED": False, "SMTP_REQUIRE_TLS": False}.items():
      monkeypatch.setattr(settings, name, value)
    smtp_settings = read_smtp_settings()
    assert smtp_settings is not None
    assert (smtp_settings.user, smtp_settings.password, smtp_settings.reject_unauthorized, smtp_settings.require_tls) == ("relay", "s3cret", False, False)

  async def test_requires_starttls_by_default_outside_development_and_testing(self, relay: Relay, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SMTP_REQUIRE_TLS", None)
    monkeypatch.setattr(settings, "ENV", Environment.production)
    assert read_smtp_settings().require_tls is True  # type: ignore[union-attr]
    monkeypatch.setattr(settings, "ENV", Environment.development)
    assert read_smtp_settings().require_tls is False  # type: ignore[union-attr]


class TestSmtpEmailService:
  async def test_reports_not_configured_and_sends_nothing_without_settings(self, relay: Relay, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", "")
    service = SmtpEmailService()
    assert service.is_configured() is False
    result = await service.send_email(_send())
    assert (result.success, result.error) == (False, "Email service is not configured")
    assert relay.calls == []

  async def test_connects_with_auth_only_when_a_user_is_set_and_starttls_required(self, relay: Relay, monkeypatch: pytest.MonkeyPatch) -> None:
    await SmtpEmailService().send_email(_send())
    kwargs = relay.calls[0][1]
    assert (kwargs["hostname"], kwargs["port"], kwargs["use_tls"], kwargs["start_tls"], kwargs["validate_certs"]) == ("smtp.example.se", 587, False, True, True)
    assert (kwargs["username"], kwargs["password"]) == (None, None)

    monkeypatch.setattr(settings, "SMTP_USERNAME", "relay-user")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "hemligt")
    monkeypatch.setattr(settings, "SMTP_USE_TLS", True)
    monkeypatch.setattr(settings, "SMTP_PORT", 465)
    monkeypatch.setattr(settings, "SMTP_TLS_REJECT_UNAUTHORIZED", False)
    await SmtpEmailService().send_email(_send())
    kwargs = relay.calls[1][1]
    assert (kwargs["username"], kwargs["password"], kwargs["port"], kwargs["use_tls"], kwargs["start_tls"], kwargs["validate_certs"]) == (
      "relay-user",
      "hemligt",
      465,
      True,
      False,
      False,
    )

  async def test_lets_smtp_require_tls_false_opt_a_lan_relay_out_of_mandatory_starttls(self, relay: Relay, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SMTP_REQUIRE_TLS", False)
    await SmtpEmailService().send_email(_send())
    assert relay.calls[0][1]["start_tls"] is None

  async def test_builds_the_message_and_strips_injection_characters_from_the_from_header(self, relay: Relay) -> None:
    result = await SmtpEmailService().send_email(
      _send(
        to=["a@b.se", "c@d.se"],
        cc="e@f.se",
        bcc=["hemlig@g.se"],
        subject="Faktura 1001",
        html="<p>Hej</p>",
        text="Hej",
        reply_to="svar@example.se",
        from_name="Nordvik <Bygg>\r\nX-Injected: 1",
        attachments=[
          EmailAttachment(filename="f.pdf", content="UERG", content_type="application/pdf"),
          EmailAttachment(filename="g.pdf", content=b"PDF2"),
        ],
      )
    )
    assert (result.success, result.provider) == (True, "smtp")
    message, kwargs = relay.calls[0]
    assert result.message_id == message["Message-ID"]
    # The colon in the sanitized name makes RFC 5322 require quoting.
    assert relay.from_(0) == '"Nordvik ByggX-Injected: 1" <faktura@example.se>'
    assert message["To"] == "a@b.se, c@d.se"
    assert message["Cc"] == "e@f.se"
    assert message["Bcc"] is None
    assert message["Reply-To"] == "svar@example.se"
    assert message["Subject"] == "Faktura 1001"
    assert kwargs["recipients"] == ["a@b.se", "c@d.se", "e@f.se", "hemlig@g.se"]
    body = message.get_body(("plain",))
    html = message.get_body(("html",))
    assert body is not None and body.get_content().strip() == "Hej"
    assert html is not None and html.get_content().strip() == "<p>Hej</p>"
    attachments = list(message.iter_attachments())
    assert [(a.get_filename(), a.get_content_type(), a.get_content()) for a in attachments] == [
      ("f.pdf", "application/pdf", b"PDF"),
      ("g.pdf", "application/octet-stream", b"PDF2"),
    ]

  async def test_sends_from_the_company_sender_with_the_same_injection_guard(self, relay: Relay) -> None:
    service = SmtpEmailService()
    await service.send_email(_send(from_name="ignored when from is explicit", from_=EmailFrom(name="Nordvik Bygg AB", address=" Faktura@Nordvik.se ")))
    assert relay.from_(0) == "Nordvik Bygg AB <faktura@nordvik.se>"
    await service.send_email(_send(from_=EmailFrom(name="Nordvik, Bygg <AB>\r\nBcc: x", address="faktura@nordvik.se")))
    assert relay.from_(1) == '"Nordvik, Bygg ABBcc: x" <faktura@nordvik.se>'

  async def test_falls_back_to_the_platform_sender_when_from_is_malformed(self, relay: Relay) -> None:
    await SmtpEmailService().send_email(_send(from_name="Nordvik", from_=EmailFrom(name="Nordvik", address="not an address")))
    assert relay.from_(0) == "Nordvik <faktura@example.se>"
    assert len(relay.calls) == 1

  async def test_uses_the_app_name_alone_as_the_platform_sender_when_no_from_name_is_given(self, relay: Relay) -> None:
    await SmtpEmailService().send_email(_send())
    assert relay.from_(0) == '"Fortknox, evil" <faktura@example.se>'

  async def test_sends_as_the_brand_sender_and_retries_as_the_platform_sender_if_refused(self, relay: Relay) -> None:
    service = SmtpEmailService()
    await service.send_email(_send(from_name="Siffra", from_address="noreply@post.siffra.se"))
    assert relay.from_(0) == "Siffra <noreply@post.siffra.se>"
    relay.failures.append(RuntimeError("5.7.60 SMTP; Client does not have permissions to send as this sender"))
    result = await service.send_email(_send(from_name="Siffra", from_address="noreply@post.siffra.se"))
    assert (result.success, result.provider) == (True, "smtp")
    assert len(relay.calls) == 3
    assert relay.from_(1) == "Siffra <noreply@post.siffra.se>"
    assert relay.from_(2) == "Siffra <faktura@example.se>"

  async def test_strips_header_injection_attempts_from_from_name_and_from_address(self, relay: Relay) -> None:
    assert (
      build_smtp_from_header(
        default_from_email="faktura@example.se", app_name="Fortknox", from_name="Evil\r\nName", from_address="noreply@post.siffra.se>\r\n<evil@x.se"
      )
      == "EvilName <noreply@post.siffra.seevil@x.se>"
    )

  async def test_retries_once_as_the_platform_sender_when_the_relay_refuses_the_company_sender(self, relay: Relay) -> None:
    relay.failures.append(RuntimeError("5.7.60 SMTP; Client does not have permissions to send as this sender"))
    result = await SmtpEmailService().send_email(_send(from_name="Nordvik", from_=EmailFrom(name="Nordvik Bygg AB", address="faktura@nordvik.se")))
    assert result.success is True
    assert [relay.from_(0), relay.from_(1)] == ["Nordvik Bygg AB <faktura@nordvik.se>", "Nordvik <faktura@example.se>"]

  async def test_does_not_retry_when_the_platform_sender_itself_is_refused(self, relay: Relay) -> None:
    relay.failures.append(RuntimeError("421 relay busy"))
    result = await SmtpEmailService().send_email(_send(from_name="Nordvik"))
    assert (result.success, result.provider, result.error) == (False, "smtp", "421 relay busy")
    assert len(relay.calls) == 1

  async def test_returns_the_relay_error_instead_of_raising(self, relay: Relay) -> None:
    relay.failures.append(RuntimeError("535 Authentication failed"))
    result = await SmtpEmailService().send_email(_send())
    assert (result.success, result.error) == (False, "535 Authentication failed")

  async def test_a_changed_setting_applies_to_the_next_send(self, relay: Relay, monkeypatch: pytest.MonkeyPatch) -> None:
    # nodemailer kept one transport and rebuilt it when the settings changed; aiosmtplib connects per send.
    await SmtpEmailService().send_email(_send())
    monkeypatch.setattr(settings, "SMTP_PORT", 2525)
    await SmtpEmailService().send_email(_send())
    assert [kwargs["port"] for _, kwargs in relay.calls] == [587, 2525]
