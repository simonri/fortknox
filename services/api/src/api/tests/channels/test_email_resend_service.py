"""Ports of src/extensions/general/email/__tests__/resend-service.test.ts and email-provider.test.ts (api.mailer.resend,
api.mailer.provider). The SDK's send is faked at `resend_request`; one case checks the REST request itself."""

import json
from typing import Any

import httpx
import pytest
from api.mailer import provider, resend
from api.mailer.provider import configure_email_service, create_email_service, resolve_email_provider
from api.mailer.resend import ResendEmailService, build_from_header, is_definite_rejection
from api.mailer.service import EmailAttachment, EmailFrom, NoopEmailService, SendEmailOptions, SendEmailResult, get_email_service, register_email_service
from api.mailer.smtp import SmtpEmailService
from api.settings import Environment, settings
from api.supplier_invoices import resend_inbound
from api.supplier_invoices.resend_inbound import ResendResult
from api.tests.banking.enable_banking_harness import RecordingLog

pytestmark = pytest.mark.asyncio

HANS = EmailFrom(name="Hans Bolag AB", address="faktura@hansbolag.example")
NOT_VERIFIED = {"message": "The hansbolag.example domain is not verified", "statusCode": 403, "name": "validation_error"}


class Send:
  def __init__(self) -> None:
    self.answers: list[ResendResult | Exception] = []
    self.calls: list[tuple[dict[str, Any], str | None]] = []

  async def __call__(self, method: str, path: str, *, json: dict[str, Any], idempotency_key: str | None = None) -> ResendResult:
    assert (method, path) == ("POST", "/emails")
    self.calls.append((json, idempotency_key))
    answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
    if isinstance(answer, Exception):
      raise answer
    return answer

  @property
  def senders(self) -> list[str]:
    return [payload["from"] for payload, _ in self.calls]


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "RESEND_API_KEY", "test-key")
  monkeypatch.setattr(settings, "MAIL_FROM", "Fortknox <noreply@platform.example>")


@pytest.fixture
def send(monkeypatch: pytest.MonkeyPatch, platform: None) -> Send:
  fake = Send()
  monkeypatch.setattr(resend, "resend_request", fake)
  monkeypatch.setattr(resend, "log", RecordingLog())
  return fake


async def mail(**over: Any) -> SendEmailResult:
  options = {"to": "kund@example.com", "subject": "Faktura 1", "html": "<p>x</p>", "from_name": "Hans Bolag AB", **over}
  return await ResendEmailService().send_email(SendEmailOptions(**options))


def accepted(message_id: str) -> ResendResult:
  return ResendResult(data={"id": message_id})


def rejected(message: str, status: int | None, name: str = "validation_error") -> ResendResult:
  return ResendResult(error={"message": message, "statusCode": status, "name": name})


@pytest.mark.usefixtures("platform")
class TestBuildFromHeader:
  async def test_renders_the_company_name_alone_on_the_platform_address(self) -> None:
    assert build_from_header(from_name="Hans Bolag AB") == "Hans Bolag AB <noreply@platform.example>"

  async def test_renders_the_bare_app_sender_without_a_company_name(self) -> None:
    assert build_from_header() == "Fortknox <noreply@platform.example>"

  async def test_renders_an_explicit_sender(self) -> None:
    header = build_from_header(from_name="ignored", from_=("Hans Bolag AB", "faktura@hansbolag.example"))
    assert header == "Hans Bolag AB <faktura@hansbolag.example>"

  async def test_rides_the_brand_address_when_from_address_is_set(self) -> None:
    assert build_from_header(from_name="Siffra", from_address="noreply@post.siffra.se") == "Siffra <noreply@post.siffra.se>"

  async def test_uses_the_bare_address_when_from_address_is_set_without_from_name(self) -> None:
    assert build_from_header(from_address="noreply@post.siffra.se") == "noreply@post.siffra.se"

  async def test_strips_header_injection_characters_from_the_explicit_name(self) -> None:
    header = build_from_header(from_=("Hans <Bolag>\r\nBcc: x", "faktura@hansbolag.example"))
    assert header == '"Hans BolagBcc: x" <faktura@hansbolag.example>'

  @pytest.mark.parametrize(
    ("name", "encoded"),
    [
      ("Hans Bolag AB", "Hans Bolag AB"),
      ('Hans "Bolag", AB', '"Hans \\"Bolag\\", AB"'),
      ("Back\\slash", '"Back\\\\slash"'),
      ("Hans Bolag, AB", '"Hans Bolag, AB"'),
    ],
  )
  async def test_quotes_a_display_name_only_when_it_carries_rfc_5322_specials(self, name: str, encoded: str) -> None:
    assert build_from_header(from_=(name, "faktura@hansbolag.example")) == f"{encoded} <faktura@hansbolag.example>"
    assert build_from_header(from_name=name) == f"{encoded} <noreply@platform.example>"

  @pytest.mark.parametrize("sender", [("Hans", "not an address"), ("   ", "faktura@hansbolag.example")])
  async def test_falls_back_to_the_platform_sender_when_the_explicit_one_is_malformed(self, sender: tuple[str, str]) -> None:
    assert build_from_header(from_name="Hans Bolag AB", from_=sender) == "Hans Bolag AB <noreply@platform.example>"


class TestSendEmail:
  async def test_sends_once_as_the_platform_sender_when_no_explicit_from_is_given(self, send: Send) -> None:
    send.answers = [accepted("msg_1")]
    assert await mail() == SendEmailResult(success=True, provider="resend", message_id="msg_1")
    assert send.senders == ["Hans Bolag AB <noreply@platform.example>"]

  async def test_sends_as_the_company_sender_when_resend_accepts_it(self, send: Send) -> None:
    send.answers = [accepted("msg_2")]
    assert (await mail(from_=HANS)).success
    assert send.senders == ["Hans Bolag AB <faktura@hansbolag.example>"]

  async def test_sends_as_the_brand_sender_when_from_address_is_set(self, send: Send) -> None:
    send.answers = [accepted("msg_b")]
    assert (await mail(from_name="Siffra", from_address="noreply@post.siffra.se")).success
    assert send.senders == ["Siffra <noreply@post.siffra.se>"]

  async def test_sanitizes_header_injection_attempts_in_name_and_address_parts(self, send: Send) -> None:
    send.answers = [accepted("msg_s")]
    await mail(from_name="Evil\r\nName", from_address="noreply@post.siffra.se>\r\n<evil@x.se")
    assert send.senders == ["EvilName <noreply@post.siffra.seevil@x.se>"]

  async def test_retries_once_as_the_platform_sender_when_resend_rejects_the_company_sender(self, send: Send) -> None:
    send.answers = [ResendResult(error=NOT_VERIFIED), accepted("msg_3")]
    assert await mail(from_=HANS) == SendEmailResult(success=True, provider="resend", message_id="msg_3")
    assert send.senders == ["Hans Bolag AB <faktura@hansbolag.example>", "Hans Bolag AB <noreply@platform.example>"]
    # Same recipients and content on the retry.
    first, retry = ({k: v for k, v in payload.items() if k != "from"} for payload, _ in send.calls)
    assert first == retry == {"to": ["kund@example.com"], "subject": "Faktura 1", "html": "<p>x</p>"}

  async def test_retries_once_as_the_platform_sender_when_resend_rejects_the_brand_sender(self, send: Send) -> None:
    send.answers = [rejected("The post.siffra.se domain is not verified", 403), accepted("msg_4")]
    result = await mail(from_name="Siffra", from_address="noreply@post.siffra.se")
    assert result == SendEmailResult(success=True, provider="resend", message_id="msg_4")
    assert send.senders == ["Siffra <noreply@post.siffra.se>", "Siffra <noreply@platform.example>"]

  async def test_does_not_retry_a_platform_sender_failure(self, send: Send) -> None:
    send.answers = [rejected("invalid recipient", 422)]
    assert await mail() == SendEmailResult(success=False, provider="resend", error="invalid recipient", outcome_unknown=False)
    assert len(send.calls) == 1

  async def test_reports_the_platform_sender_error_when_the_fallback_also_fails(self, send: Send) -> None:
    send.answers = [rejected("domain not verified", 403), rejected("rate limited", 429, "rate_limit_exceeded")]
    assert await mail(from_=HANS) == SendEmailResult(success=False, provider="resend", error="rate limited", outcome_unknown=False)
    assert len(send.calls) == 2

  @pytest.mark.parametrize(
    "answer",
    [
      rejected("Unable to fetch data. The request could not be resolved.", None, "application_error"),
      rejected("Internal server error", 500, "internal_server_error"),
      rejected("Same idempotency key used while the first request is processing", 409, "concurrent_idempotent_requests"),
    ],
    ids=["no answer at all", "a server error", "an idempotency conflict"],
  )
  async def test_never_falls_back_when_the_mail_may_have_gone_out(self, send: Send, answer: ResendResult) -> None:
    send.answers = [answer]
    assert answer.error is not None
    assert await mail(from_=HANS) == SendEmailResult(success=False, provider="resend", error=answer.error["message"], outcome_unknown=True)
    assert len(send.calls) == 1

  async def test_does_not_fall_back_on_a_rate_limit_which_is_not_about_the_sender(self, send: Send) -> None:
    send.answers = [rejected("Too many requests", 429, "rate_limit_exceeded")]
    assert await mail(from_=HANS) == SendEmailResult(success=False, provider="resend", error="Too many requests", outcome_unknown=False)
    assert len(send.calls) == 1

  async def test_says_the_outcome_is_unknown_when_the_send_raises(self, send: Send) -> None:
    send.answers = [RuntimeError("socket hang up")]
    assert await mail() == SendEmailResult(success=False, provider="resend", error="socket hang up", outcome_unknown=True)

  async def test_passes_the_idempotency_key_and_a_key_of_its_own_to_the_platform_sender_retry(self, send: Send) -> None:
    send.answers = [rejected("domain not verified", 403), accepted("msg_5")]
    assert (await mail(from_=HANS, idempotency_key="reminder-rem-1-1765969200000")).success
    assert [key for _, key in send.calls] == ["reminder-rem-1-1765969200000", "reminder-rem-1-1765969200000:platform-sender"]

  async def test_sends_without_a_key_when_none_is_given(self, send: Send) -> None:
    send.answers = [accepted("msg_6")]
    await mail()
    assert [key for _, key in send.calls] == [None]

  @pytest.mark.parametrize(
    ("setting", "value"),
    [("RESEND_API_KEY", ""), ("MAIL_FROM", "noreply@localhost"), ("MAIL_FROM", ""), ("MAIL_FROM", "Fortknox <noreply@fortknox.example>")],
  )
  async def test_unconfigured_sends_nothing(self, send: Send, monkeypatch: pytest.MonkeyPatch, setting: str, value: str) -> None:
    monkeypatch.setattr(settings, setting, value)
    assert ResendEmailService().is_configured() is False
    assert await mail() == SendEmailResult(success=False, error="Email service is not configured", outcome_unknown=False)
    assert send.calls == []

  async def test_the_rest_request_is_the_one_the_sdk_made(self, platform: None, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
      seen.append(request)
      return httpx.Response(200, json={"id": "msg_7"})

    client = httpx.AsyncClient
    monkeypatch.setattr(resend_inbound.httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(answer)))
    files = [EmailAttachment(filename="f.pdf", content=b"PDF", content_type="application/pdf"), EmailAttachment(filename="g.pdf", content="UERGMg==")]
    result = await mail(cc="cc@example.com", bcc=[], text="x", reply_to="svar@example.se", attachments=files, idempotency_key="key-1")
    assert result.message_id == "msg_7"
    [request] = seen
    assert (request.method, str(request.url)) == ("POST", "https://api.resend.com/emails")
    assert (request.headers["authorization"], request.headers["idempotency-key"]) == ("Bearer test-key", "key-1")
    assert json.loads(request.content) == {
      "from": "Hans Bolag AB <noreply@platform.example>",
      "to": ["kund@example.com"],
      "cc": ["cc@example.com"],
      "subject": "Faktura 1",
      "html": "<p>x</p>",
      "text": "x",
      "reply_to": "svar@example.se",
      "attachments": [{"filename": "f.pdf", "content": "UERG", "content_type": "application/pdf"}, {"filename": "g.pdf", "content": "UERGMg=="}],
    }


async def test_a_definite_rejection_is_a_4xx_answer_other_than_an_idempotency_conflict() -> None:
  assert [s for s in (403, 422, 429, 409, 500, None) if is_definite_rejection({"statusCode": s})] == [403, 422, 429]
  assert is_definite_rejection({}) is False


class TestEmailProvider:
  @pytest.mark.parametrize(
    ("explicit", "key", "host", "expected"),
    [
      ("", "", "", "resend"),
      ("", "", "smtp.example.se", "smtp"),
      ("", "re_x", "smtp.example.se", "resend"),
      (" SMTP ", "re_x", "smtp.example.se", "smtp"),
      ("resend", "", "smtp.example.se", "resend"),
      ("sendgrid", "", "smtp.example.se", "smtp"),
    ],
    ids=["nothing configured", "smtp host without a key", "both present", "explicit smtp", "explicit resend", "unknown value"],
  )
  async def test_resolves_the_provider(self, monkeypatch: pytest.MonkeyPatch, explicit: str, key: str, host: str, expected: str) -> None:
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", explicit)
    monkeypatch.setattr(settings, "RESEND_API_KEY", key)
    monkeypatch.setattr(settings, "SMTP_HOST", host)
    assert resolve_email_provider() == expected
    assert isinstance(create_email_service(), SmtpEmailService if expected == "smtp" else ResendEmailService)

  async def test_registers_the_service_when_the_extension_is_enabled_and_never_in_tests(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "smtp")
    monkeypatch.setattr(provider, "configured_extension_ids", lambda: ("email",))
    try:
      configure_email_service()
      assert isinstance(get_email_service(), NoopEmailService)
      monkeypatch.setattr(settings, "ENV", Environment.development)
      configure_email_service()
      assert isinstance(get_email_service(), SmtpEmailService)
      # The core-only build sends no mail, as without the extension.
      register_email_service(NoopEmailService())
      monkeypatch.setattr(provider, "configured_extension_ids", lambda: ())
      configure_email_service()
      assert isinstance(get_email_service(), NoopEmailService)
    finally:
      register_email_service(NoopEmailService())
