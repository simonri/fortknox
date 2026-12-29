"""The attest and signing mail senders; port of src/lib/email/__tests__/send-attest-batch.test.ts,
send-signing-completed.test.ts and send-signing-request.test.ts.

The TS mocks getEmailService, getSenderForCompany and resolveSigningMailIdentity; the same seams are patched here.
The signed copy's facts and its initials tile print through corporate's signing stubs (format_signing_moment,
format_signing_short_moment, company_initials), stood in with fixed answers until corporate.api.07 ports them.
"""

import asyncio
import json
from decimal import Decimal
from typing import Any

import pytest
import structlog
from api.mailer import (
  brand_sender,
  send_attest_batch,
  send_attest_decision,
  send_attest_request,
  send_bank_connect_invite,
  send_payment_signing_request,
  send_signing_completed,
  send_signing_request,
  signing_mail_sender,
)
from api.mailer.attest_batch_templates import AttestBatchEmailData, AttestBatchEmailInvoice
from api.mailer.attest_decision_templates import AttestDecisionEmailData, AttestDecisionEmailInvoice
from api.mailer.attest_notice_templates import AttestNoticeEmailData, AttestNoticeEmailInvoice
from api.mailer.attest_request_templates import AttestRequestEmailData
from api.mailer.brand_sender import BrandSender
from api.mailer.service import EmailAttachment, SendEmailOptions, SendEmailResult
from api.mailer.signing_completed_templates import SigningCompletedSigner
from api.mailer.signing_mail_sender import SigningMailIdentity
from api.signing import format as signing_format
from api.signing import logo as signing_logo
from api.tests.platform.mail_fakes import make_brand
from api.transactions.payments import signing_link_expiry
from structlog.testing import capture_logs


class FakeEmailService:
  """vi.fn() sendEmail / isConfigured: `answer` is a result, an exception to raise, or a callable returning either."""

  def __init__(self) -> None:
    self.configured = True
    self.answers: list[Any] = []
    self.answer: Any = SendEmailResult(success=True, message_id="m-1")
    self.calls: list[SendEmailOptions] = []

  def is_configured(self) -> bool:
    return self.configured

  async def send_email(self, options: SendEmailOptions) -> SendEmailResult:
    self.calls.append(options)
    answer = self.answers.pop(0) if self.answers else self.answer
    if callable(answer):
      answer = await answer()
    if isinstance(answer, BaseException):
      raise answer
    return answer


class Recorder:
  """vi.fn().mockResolvedValue / mockRejectedValue for an async seam."""

  def __init__(self, result: Any) -> None:
    self.result = result
    self.calls: list[tuple[Any, ...]] = []

  async def __call__(self, *args: Any) -> Any:
    self.calls.append(args)
    if isinstance(self.result, BaseException):
      raise self.result
    return self.result


LOG = structlog.get_logger("test.mail-senders")

pytestmark = pytest.mark.asyncio


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> FakeEmailService:
  fake = FakeEmailService()
  for module in (send_attest_batch, send_signing_completed, send_signing_request):
    monkeypatch.setattr(module, "get_email_service", lambda: fake)
  return fake


# ── send-attest-batch.test.ts ──────────────────────────────────────────────────────────────────────────────────


def _invoice() -> dict[str, Any]:
  return {"supplier_name": "Möbelfirman AB", "invoice_number": "1", "arrival_number": 7, "total": Decimal(100), "currency": "SEK", "due_date": "2026-11-05"}


async def batch_mail() -> send_attest_batch.AttestMailSendResult:
  return await send_attest_batch.send_attest_batch_mail(
    company_id="c1",
    email="kim@client.example",
    log=LOG,
    data=AttestBatchEmailData(
      kind="request",
      company_name="Kundbolaget AB",
      invoices=[AttestBatchEmailInvoice(**_invoice())],
      registered_by=None,
      url="https://byra.accounted.se/attest/lista/t",
    ),
  )


async def notice() -> send_attest_batch.AttestMailSendResult:
  return await send_attest_batch.send_attest_notice_mail(
    company_id="c1",
    email="alex@byra.example",
    log=LOG,
    data=AttestNoticeEmailData(
      kind="overdue",
      company_name="Kundbolaget AB",
      invoices=[AttestNoticeEmailInvoice(**_invoice())],
      url="https://byra.accounted.se/supplier-invoices?tab=registered",
      reason="registrant",
    ),
  )


SENT = send_attest_batch.AttestMailSendResult(outcome="sent")
UNKNOWN = send_attest_batch.AttestMailSendResult(outcome="unknown")
REFUSED = send_attest_batch.AttestMailSendResult(outcome="refused")
UNAVAILABLE = send_attest_batch.AttestMailSendResult(outcome="unavailable")


@pytest.fixture
def sender_for_company(monkeypatch: pytest.MonkeyPatch) -> Recorder:
  recorder = Recorder(BrandSender(from_name="Byrån", from_address="noreply@byra.example", reply_to=None, brand=make_brand(app_name="Byrån")))
  monkeypatch.setattr(brand_sender, "get_sender_for_company", recorder)
  return recorder


@pytest.mark.usefixtures("service", "sender_for_company")
class TestTheAttestMailSender:
  async def test_answers_sent_when_the_provider_took_it(self, service: FakeEmailService) -> None:
    service.answer = SendEmailResult(success=True, message_id="m-1")
    assert await batch_mail() == SENT
    assert service.calls[0].from_name == "Byrån"
    assert "BYRÅN" in service.calls[0].html

  async def test_answers_unknown_when_the_mail_may_have_gone_out_a_lost_or_late_answer_a_server_error_a_throw(self, service: FakeEmailService) -> None:
    service.answer = SendEmailResult(success=False, error="socket hang up", outcome_unknown=True)
    assert await batch_mail() == UNKNOWN
    # The service could not tell: read as unknown.
    service.answer = SendEmailResult(success=False, error="boom")
    assert await batch_mail() == UNKNOWN
    service.answer = RuntimeError("fetch failed")
    assert await batch_mail() == UNKNOWN
    service.answer = SendEmailResult(success=False, error="Gateway timeout", outcome_unknown=True)
    assert await notice() == UNKNOWN

  async def test_answers_unknown_when_the_provider_does_not_answer_in_time(self, service: FakeEmailService, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(send_attest_batch, "ATTEST_SEND_TIMEOUT_MS", 50)
    release = asyncio.Event()

    async def never() -> SendEmailResult:
      await release.wait()
      return SendEmailResult(success=True, message_id="late")

    service.answer = never
    assert await batch_mail() == UNKNOWN
    # The late send was not cancelled: it may still go out, as the TS's Promise.race left it.
    (late,) = send_attest_batch._late_sends
    release.set()
    assert (await late).message_id == "late"

  async def test_answers_refused_only_when_nothing_went_out_the_provider_said_no_or_the_mail_was_never_handed_over(
    self, service: FakeEmailService, sender_for_company: Recorder
  ) -> None:
    service.answer = SendEmailResult(success=False, error="Invalid `to` field", outcome_unknown=False)
    assert await batch_mail() == REFUSED
    assert await notice() == REFUSED
    sender_for_company.result = RuntimeError("brand not readable")
    service.calls.clear()
    assert await batch_mail() == REFUSED
    assert service.calls == []

  async def test_answers_refused_when_the_mail_service_cannot_even_be_reached_nothing_went_out(
    self, service: FakeEmailService, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    def init_failed() -> None:
      raise RuntimeError("init failed")

    monkeypatch.setattr(send_attest_batch, "get_email_service", init_failed)
    assert await batch_mail() == REFUSED
    assert await notice() == REFUSED
    assert service.calls == []

  async def test_answers_unavailable_without_a_mail_service(self, service: FakeEmailService) -> None:
    service.configured = False
    assert await batch_mail() == UNAVAILABLE
    assert service.calls == []


# ── send-signing-completed.test.ts and send-signing-request.test.ts ────────────────────────────────────────────


@pytest.fixture
def identity(monkeypatch: pytest.MonkeyPatch) -> Recorder:
  recorder = Recorder(None)
  monkeypatch.setattr(signing_mail_sender, "resolve_signing_mail_identity", recorder)
  return recorder


@pytest.fixture
def signing_stand_ins(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(signing_format, "format_signing_moment", lambda iso: {"2026-10-17T12:05:00.000Z": "17 oktober 2026 kl. 14:05"}[iso])
  monkeypatch.setattr(signing_format, "format_signing_short_moment", lambda iso: {"2026-10-17T12:05:00.000Z": "17 okt 2026, 14:05"}[iso])
  monkeypatch.setattr(signing_logo, "company_initials", lambda name: {"Bolaget AB": "BA"}[name])


SESSION: Any = object()
COMPLETED: dict[str, Any] = {
  "session": SESSION,
  "company_id": "company-1",
  "company_name": "Bolaget AB",
  "title": "Hyresavtal",
  "completed_at": "2026-10-17T12:05:00.000Z",
  "signers": [SigningCompletedSigner(name="Anna Andersson", role="VD", signed_at="2026-10-17T12:05:00.000Z")],
  "page_count": 2,
  "verify_url": "https://app.accounted.se/verifiera",
  "recipients": ["anna@example.se", "karin@byran.se"],
  "pdf": send_signing_completed.SignedPdf(filename="hyresavtal-signerad.pdf", bytes=bytes([0x25, 0x50, 0x44, 0x46])),
  "log": LOG,
}


def _no_address(logs: list[dict[str, Any]], level: str) -> bool:
  return "@" not in json.dumps([entry for entry in logs if entry["log_level"] == level], default=str)


@pytest.mark.usefixtures("signing_stand_ins")
class TestSendSigningCompletedMail:
  @pytest.fixture(autouse=True)
  def _identity(self, identity: Recorder) -> None:
    identity.result = SigningMailIdentity(from_name="Bolaget AB via Accounted", from_address=None, reply_to=None, platform_name="Accounted", logo=None)

  async def test_sends_one_mail_per_recipient_with_the_signed_pdf_attached_as_company_via_platform(self, service: FakeEmailService, identity: Recorder) -> None:
    with capture_logs() as logs:
      assert await send_signing_completed.send_signing_completed_mail(**COMPLETED) == 2
    assert identity.calls == [(SESSION, "company-1", "Bolaget AB")]
    assert [c.to for c in service.calls] == ["anna@example.se", "karin@byran.se"]
    first = service.calls[0]
    assert first.from_name == "Bolaget AB via Accounted"
    assert first.subject == "Signerat: Hyresavtal"
    assert first.from_address is None
    assert first.reply_to is None
    assert "2 sidor &middot; 1 av 1 har signerat" in first.html
    assert first.attachments == [EmailAttachment(filename="hyresavtal-signerad.pdf", content=bytes([0x25, 0x50, 0x44, 0x46]), content_type="application/pdf")]
    # Never an address in the log.
    assert _no_address(logs, "info")

  async def test_keeps_a_brands_own_sender_and_reply_to(self, service: FakeEmailService, identity: Recorder) -> None:
    identity.result = SigningMailIdentity(
      from_name="Byrån Ekonomi", from_address="noreply@byran.se", reply_to="kontakt@byran.se", platform_name="Byrån Ekonomi", logo=None
    )
    await send_signing_completed.send_signing_completed_mail(**COMPLETED)
    sent = service.calls[0]
    assert (sent.from_name, sent.from_address, sent.reply_to) == ("Byrån Ekonomi", "noreply@byran.se", "kontakt@byran.se")
    assert "med Byrån Ekonomi." in sent.html

  async def test_counts_only_what_went_out_and_never_throws_on_a_failed_send(self, service: FakeEmailService) -> None:
    service.answers = [SendEmailResult(success=False, error="bounced")]
    with capture_logs() as logs:
      assert await send_signing_completed.send_signing_completed_mail(**COMPLETED) == 1
    assert len([e for e in logs if e["log_level"] == "error"]) == 1
    assert _no_address(logs, "error")

  async def test_sends_nothing_without_recipients_or_a_configured_mail_service(self, service: FakeEmailService) -> None:
    assert await send_signing_completed.send_signing_completed_mail(**{**COMPLETED, "recipients": []}) == 0
    service.configured = False
    assert await send_signing_completed.send_signing_completed_mail(**COMPLETED) == 0
    assert service.calls == []


REQUEST: dict[str, Any] = {
  "session": SESSION,
  "company_id": "company-1",
  "company_name": "Arcim Technology AB",
  "requester": "Anna Andersson",
  "title": "Testavtal",
  "email": "emil@example.se",
  "url": "https://app.accounted.se/signera/tok_en",
  "expires_at": "2026-11-05T08:18:00.000Z",
  "message": None,
  "page_count": 3,
  "signer_count": 2,
  "log": LOG,
}


class TestSendSigningRequestMail:
  @pytest.fixture(autouse=True)
  def _identity(self, identity: Recorder) -> None:
    identity.result = SigningMailIdentity(
      from_name="Arcim Technology AB via Accounted",
      from_address=None,
      reply_to=None,
      platform_name="Accounted",
      logo=signing_logo.MailLogo(src="https://storage.example.test/logos/c/logo-1.png", width=47, height=48),
    )

  async def test_mails_the_link_as_company_via_platform_with_the_logo_and_the_document_card(self, service: FakeEmailService, identity: Recorder) -> None:
    with capture_logs() as logs:
      assert await send_signing_request.send_signing_request_mail(**REQUEST) is True
    assert identity.calls == [(SESSION, "company-1", "Arcim Technology AB")]
    sent = service.calls[0]
    assert (sent.to, sent.subject, sent.from_name) == ("emil@example.se", "Signera: Testavtal", "Arcim Technology AB via Accounted")
    assert sent.from_address is None
    assert "Anna Andersson på Arcim Technology AB ber dig signera ett dokument" in sent.html
    assert "3 sidor &middot; 2 undertecknare &middot; gäller till 5 november kl. 09:18" in sent.html
    assert '<img src="https://storage.example.test/logos/c/logo-1.png" width="47" height="48"' in sent.html
    assert sent.text is not None and "Läs och signera: https://app.accounted.se/signera/tok_en" in sent.text
    # The URL carries the token and the address is the signer's: neither is logged.
    info = json.dumps([e for e in logs if e["log_level"] == "info"], default=str)
    assert "tok_en" not in info
    assert "@" not in info

  async def test_marks_a_reminder_in_the_subject_and_the_heading(self, service: FakeEmailService) -> None:
    await send_signing_request.send_signing_request_mail(**{**REQUEST, "reminder": True, "page_count": None})
    sent = service.calls[0]
    assert sent.subject == "Signera: Testavtal (påminnelse)"
    assert "väntar på din underskrift" in sent.html
    assert ">2 undertecknare &middot; gäller till" in sent.html

  async def test_answers_email_sent_false_and_never_throws_when_the_mail_does_not_go_out(self, service: FakeEmailService, identity: Recorder) -> None:
    service.answer = SendEmailResult(success=False, error="bounced")
    assert await send_signing_request.send_signing_request_mail(**REQUEST) is False
    service.configured = False
    assert await send_signing_request.send_signing_request_mail(**REQUEST) is False
    assert len(identity.calls) == 1


# ── send-attest-decision.ts, send-attest-request.ts, send-bank-connect-invite.ts, send-payment-signing-request.ts ──
# No TS test of their own: the brand sender, the configured check and the never-raising failure are pinned here.


def _decision_call() -> Any:
  data = AttestDecisionEmailData(
    company_name="Kundbolaget AB",
    attester_name="Kim",
    invoices=[AttestDecisionEmailInvoice(**_invoice(), decision="approved", comment=None)],
    list_url="https://byra.accounted.se/supplier-invoices?tab=to_pay",
    reason="registrant",
  )
  return send_attest_decision.send_attest_decision_mail(company_id="c1", email="alex@byra.example", data=data, log=LOG)


def _request_call() -> Any:
  data = AttestRequestEmailData(
    company_name="Kundbolaget AB",
    supplier_name="Möbelfirman AB",
    invoice_number="1",
    arrival_number=7,
    total=Decimal(100),
    currency="SEK",
    due_date="2026-11-05",
    registered_by=None,
    approve_url="https://byra.accounted.se/attest/tok?beslut=godkann",
    reject_url="https://byra.accounted.se/attest/tok?beslut=neka",
    expires_at="2026-11-12T08:00:00Z",
  )
  return send_attest_request.send_attest_request_mail(company_id="c1", email="kim@client.example", data=data, log=LOG)


def _bank_connect_call() -> Any:
  return send_bank_connect_invite.send_bank_connect_invite_mail(
    company_id="c1",
    company_name="Kundbolaget AB",
    requester="Byrån",
    bank_name=None,
    email="vd@client.example",
    url="https://byra.accounted.se/koppla/tok",
    offer_payments=False,
    log=LOG,
  )


def _payment_signing_call() -> Any:
  return send_payment_signing_request.send_payment_signing_request_mail(
    company_id="c1",
    company_name="Kundbolaget AB",
    requester="Byrån",
    order_count=2,
    total_amount=Decimal("12500.50"),
    currency="SEK",
    email="vd@client.example",
    url="https://byra.accounted.se/betala/tok",
    expires_at="2026-10-17T12:05:00.000Z",
    note=None,
    log=LOG,
  )


SENDERS = [
  pytest.param(send_attest_decision, _decision_call, "Kim godkände Möbelfirman AB", id="attest-decision"),
  pytest.param(send_attest_request, _request_call, "Attestera Möbelfirman AB", id="attest-request"),
  pytest.param(send_bank_connect_invite, _bank_connect_call, "Koppla banken för Kundbolaget AB med BankID", id="bank-connect-invite"),
  pytest.param(send_payment_signing_request, _payment_signing_call, "Signera 2 betalningar från Kundbolaget AB med BankID", id="payment-signing-request"),
]


@pytest.mark.usefixtures("sender_for_company")
class TestTheBrandMailSenders:
  @pytest.fixture(autouse=True)
  def _expiry(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(signing_link_expiry, "format_signing_link_expiry", lambda iso: "17 oktober 2026 kl. 14:05")

  @pytest.mark.parametrize(("module", "call", "subject"), SENDERS)
  async def test_sends_in_the_company_brand(self, module: Any, call: Any, subject: str, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeEmailService()
    monkeypatch.setattr(module, "get_email_service", lambda: fake)
    with capture_logs() as logs:
      assert await call() is True
    (sent,) = fake.calls
    assert sent.subject.startswith(subject)
    assert (sent.from_name, sent.from_address, sent.reply_to) == ("Byrån", "noreply@byra.example", None)
    assert "BYRÅN" in sent.html
    assert _no_address(logs, "info")

  @pytest.mark.parametrize(("module", "call", "subject"), SENDERS)
  async def test_answers_false_and_never_raises_when_the_mail_does_not_go_out(
    self, module: Any, call: Any, subject: str, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fake = FakeEmailService()
    monkeypatch.setattr(module, "get_email_service", lambda: fake)
    fake.answer = SendEmailResult(success=False, error="bounced")
    assert await call() is False
    fake.configured = False
    assert await call() is False
    assert len(fake.calls) == 1
