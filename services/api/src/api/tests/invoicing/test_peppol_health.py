"""Port of src/lib/invoices/__tests__/peppol-health.test.ts (21): the Peppol health check (invoicing.api.09).

The TS answered each rule from a table mock and read back the claim, read and delete calls it recorded. Here the
deliveries, inbound documents and claims are real rows, and a claim the TS saw deleted is a peppol_alerts row that is
gone. The mail service, resolveMemberEmail (channels' stub) and the brand sender are faked as the TS mocked them.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.logger import LogRecord, create_test_logger
from api.companies import service as companies_service
from api.invoices import peppol_health
from api.invoices.peppol_health import get_peppol_alert_recipients, run_peppol_health_check
from api.mailer import brand_sender
from api.mailer.brand_sender import BrandSender
from api.mailer.service import SendEmailResult
from api.models.user import User
from api.notifications import service as notifications
from api.settings import settings
from api.tests.invoicing.conftest import FakeEmailService, insert_customer, insert_invoice, upsert_settings
from api.tests.invoicing.peppol_rows import insert_delivery, insert_inbound, refuse_statement
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def ago(delta: timedelta) -> datetime:
  return NOW - delta


class MemberEmails:
  def __init__(self) -> None:
    self.answer: str | None = "owner@example.test"
    self.calls: list[tuple[str, str]] = []

  async def __call__(self, session: AsyncSession, company_id: Any, user_id: Any) -> str | None:
    self.calls.append((str(company_id), str(user_id)))
    return self.answer


@pytest.fixture
def member_emails(monkeypatch: pytest.MonkeyPatch) -> MemberEmails:
  fake = MemberEmails()
  monkeypatch.setattr(notifications, "resolve_member_email", fake)
  return fake


@pytest.fixture(autouse=True)
def _mail_identity(monkeypatch: pytest.MonkeyPatch) -> None:
  async def sender(company_id: Any) -> BrandSender:
    return BrandSender(from_name="Byrån", from_address=None, reply_to="support@byran.example", brand=None)

  monkeypatch.setattr(brand_sender, "get_sender_for_company", sender)
  monkeypatch.setattr(brand_sender, "get_base_url_for_brand", lambda brand: "https://app.example.test")
  monkeypatch.setattr(peppol_health, "get_support_recipient_email", lambda: "ops@example.test")
  monkeypatch.setattr(settings, "PEPPOL_ALERT_RECIPIENTS", "")


class SequencedEmail(FakeEmailService):
  """sendEmail answering one queued result (or raising one) per call, then the last again."""

  def __init__(self, answers: list[Any]) -> None:
    super().__init__()
    self.answers = answers

  async def send_email(self, options: Any) -> Any:
    self.sent.append(options)
    answer = self.answers[min(len(self.sent) - 1, len(self.answers) - 1)]
    if isinstance(answer, Exception):
      raise answer
    return answer


@pytest.fixture
def sequenced_email(monkeypatch: pytest.MonkeyPatch) -> Any:
  from api.mailer import service as mailer_service

  def install(answers: list[Any]) -> SequencedEmail:
    fake = SequencedEmail(answers)
    monkeypatch.setattr(mailer_service, "_email_service", fake)
    return fake

  return install


def sink_logger() -> tuple[Any, list[LogRecord]]:
  sink: list[LogRecord] = []
  return create_test_logger("test", sink), sink


async def failed_delivery(session: AsyncSession, company: UUID, user: User, **overrides: Any) -> dict[str, Any]:
  customer = await insert_customer(session, company, user.id, name="Kund AB")
  taken = (await session.execute(text("SELECT 1 FROM invoices WHERE company_id = :c AND invoice_number = '1042'"), {"c": company})).first()
  values: dict[str, Any] = {
    # The TS's failedDelivery is invoice 1042; the rows a test adds beside it get numbers of their own.
    "invoice_number": f"X{uuid4().hex[:8]}" if taken else "1042",
    "status": "failed",
    "status_at": ago(HOUR),
    "status_detail": "Validation error: BR-CO-15 <Invoice total>",
    "terminal_at": ago(HOUR),
    "submitted_at": ago(2 * HOUR),
    "created_at": ago(2 * HOUR),
    **overrides,
  }
  values["invoice_id"] = await insert_invoice(
    session,
    company,
    user.id,
    status=values.pop("invoice_status", "sent"),
    invoice_number=values.pop("invoice_number"),
    customer_id=values.pop("customer", customer),
  )
  return await insert_delivery(session, company, user.id, **values)


async def stuck_delivery(session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
  return await failed_delivery(
    session,
    company,
    user,
    invoice_number="1043",
    status="submission_accepted",
    status_at=ago(3 * HOUR),
    status_detail=None,
    terminal_at=None,
  )


async def retry_stuck_delivery(session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
  return await failed_delivery(
    session,
    company,
    user,
    invoice_number="1044",
    invoice_status="overdue",
    customer=None,
    status="retryable_failure",
    status_at=ago(2 * HOUR),
    status_detail="Qvalia answered 503",
    terminal_at=None,
    provider=None,
    provider_submission_id=None,
    submitted_at=None,
  )


async def unrouted_document(session: AsyncSession) -> dict[str, Any]:
  return await insert_inbound(
    session,
    {},
    provider_document_id="qv-123",
    status="unrouted",
    recipient_identifier="5561234567",
    sender_name="Leverantör AB",
    created_at=ago(45 * MINUTE).isoformat(),
  )


async def held_document(session: AsyncSession, company: UUID | None = None, **columns: Any) -> dict[str, Any]:
  values: dict[str, Any] = {
    "provider_document_id": "qv-123",
    "company_id": company,
    "recipient_identifier": "5561234567",
    "sender_name": "Leverantör AB",
    **columns,
  }
  values["created_at"] = values["created_at"].isoformat()
  return await insert_inbound(session, {}, **values)


async def alerts(session: AsyncSession) -> list[tuple[str, str, str | None]]:
  rows = await session.execute(text("SELECT kind, ref_id, company_id FROM peppol_alerts ORDER BY kind, ref_id"))
  return [(kind, str(ref_id), str(company_id) if company_id is not None else None) for kind, ref_id, company_id in rows.all()]


async def claim_earlier(session: AsyncSession, kind: str, ref_id: Any, company: UUID | None) -> None:
  await session.execute(text("INSERT INTO peppol_alerts (kind, ref_id, company_id) VALUES (:k, :r, :c)"), {"k": kind, "r": ref_id, "c": company})


@pytest_asyncio.fixture
async def acme(session: AsyncSession, company: UUID, user: User) -> UUID:
  await upsert_settings(session, company, user.id, company_name="Acme AB")
  return company


def subject_prefix() -> str:
  return f"[{companies_service.get_branding().app_name.lower()} peppol]"


@pytest.mark.asyncio
class TestRunPeppolHealthCheck:
  async def test_claims_nothing_and_reads_nothing_without_an_e_mail_service_so_the_backlog_is_reported_once_one_exists(
    self, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    email_service.configured = False
    await failed_delivery(session, company, user)
    reads: list[Any] = []

    async def find(*args: Any) -> list[Any]:
      reads.append(args)
      return []

    monkeypatch.setattr(peppol_health, "_find_problems", find)
    logger, sink = sink_logger()

    summary = await run_peppol_health_check(session, now=NOW, log=logger)

    assert summary.skipped == "email_not_configured"
    assert reads == []
    assert email_service.sent == []
    assert len([r for r in sink if r["level"] == "info"]) == 1
    assert await alerts(session) == []

  async def test_claims_a_newly_failed_delivery_sends_the_team_digest_then_mails_the_sender_in_swedish_with_a_link_to_the_invoice(
    self, session: AsyncSession, acme: UUID, user: User, email_service: FakeEmailService, member_emails: MemberEmails
  ) -> None:
    delivery = await failed_delivery(session, acme, user)
    # Outside the rule: terminal more than 7 days ago.
    await failed_delivery(session, acme, user, invoice_number="0999", terminal_at=ago(7 * DAY + MINUTE), status_at=ago(8 * DAY))

    summary = await run_peppol_health_check(session, now=NOW, log=create_test_logger("test", []))

    # The claim: kind, ref_id and the company.
    assert await alerts(session) == [("delivery_failed", str(delivery["id"]), str(acme))]
    assert len(email_service.sent) == 2
    digest, sender_mail = email_service.sent
    assert digest.to == ["ops@example.test"]
    assert digest.subject == f"{subject_prefix()} 1 nytt Peppol-problem"
    assert f"Leverans misslyckades | Acme AB ({acme}) | faktura 1042 (leverans {delivery['id']}) | 1 tim | Validation error: BR-CO-15" in digest.text

    assert member_emails.calls == [(str(acme), str(user.id))]
    assert sender_mail.to == "owner@example.test"
    assert sender_mail.subject == "Faktura 1042 kunde inte levereras via Peppol"
    assert "Fakturan 1042 till Kund AB kunde inte levereras via Peppol." in sender_mail.text
    assert "Orsak: Validation error: BR-CO-15 <Invoice total>" in sender_mail.text
    assert '"Skicka via Peppol"' in sender_mail.text
    assert "skicka PDF:en till kunden via e-post" in sender_mail.text
    assert f"https://app.example.test/invoices/{delivery['invoice_id']}" in sender_mail.text
    assert "BR-CO-15 &lt;Invoice total&gt;" in sender_mail.html
    assert f'<a href="https://app.example.test/invoices/{delivery["invoice_id"]}">' in sender_mail.html
    # Sent in the company's brand.
    assert (sender_mail.from_name, sender_mail.reply_to) == ("Byrån", "support@byran.example")

    assert summary.skipped is None
    assert summary.found == {"delivery_failed": 1, "delivery_stuck": 0, "delivery_retry_stuck": 0, "inbound_unrouted": 0}
    assert summary.claimed == {"delivery_failed": 1, "delivery_stuck": 0, "delivery_retry_stuck": 0, "inbound_unrouted": 0}
    assert (summary.digest, summary.sender_mails, summary.released) == ("sent", {"sent": 1, "failed": 0, "noRecipient": 0}, 0)

  async def test_says_the_operator_gave_no_reason_when_the_delivery_carries_none(
    self, session: AsyncSession, acme: UUID, user: User, email_service: FakeEmailService, member_emails: MemberEmails
  ) -> None:
    await failed_delivery(session, acme, user, status_detail=None)
    await run_peppol_health_check(session, now=NOW, log=create_test_logger("test", []))
    assert "Orsak: Operatören angav ingen orsak." in email_service.sent[1].text

  async def test_mails_nobody_about_a_problem_an_earlier_run_already_claimed(
    self, session: AsyncSession, acme: UUID, user: User, email_service: FakeEmailService, member_emails: MemberEmails, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    delivery = await failed_delivery(session, acme, user)
    # Claimed by an overlapping run after this run's read of earlier claims: the claim's RETURNING is empty.
    await claim_earlier(session, "delivery_failed", delivery["id"], acme)

    async def raced(session: AsyncSession, problems: list[Any]) -> list[Any]:
      return problems

    monkeypatch.setattr(peppol_health, "_unclaimed", raced)

    summary = await run_peppol_health_check(session, now=NOW, log=create_test_logger("test", []))

    assert email_service.sent == []
    assert member_emails.calls == []
    assert (summary.found["delivery_failed"], summary.claimed["delivery_failed"], summary.digest) == (1, 0, "none")

  async def test_releases_the_claim_of_a_sender_mail_that_failed_so_the_next_run_retries_it_and_pages(
    self, session: AsyncSession, acme: UUID, user: User, sequenced_email: Any, member_emails: MemberEmails
  ) -> None:
    sequenced_email([SendEmailResult(success=True), SendEmailResult(success=False, error="rate limited")])
    delivery = await failed_delivery(session, acme, user)
    logger, sink = sink_logger()

    summary = await run_peppol_health_check(session, now=NOW, log=logger)

    assert await alerts(session) == []
    assert (summary.digest, summary.sender_mails, summary.released) == ("sent", {"sent": 0, "failed": 1, "noRecipient": 0}, 1)
    paged = [r for r in sink if r["msg"] == "peppol health: sender mail failed, claim released for the next run"]
    assert len(paged) == 1
    assert paged[0]["level"] == "error"
    assert (paged[0]["alert"], paged[0]["deliveryId"], paged[0]["reason"]) == (True, str(delivery["id"]), "rate limited")

  async def test_treats_a_sender_mail_that_raises_like_one_that_failed(
    self, session: AsyncSession, acme: UUID, user: User, sequenced_email: Any, member_emails: MemberEmails
  ) -> None:
    sequenced_email([SendEmailResult(success=True), RuntimeError("socket hang up")])
    await failed_delivery(session, acme, user)
    logger, sink = sink_logger()

    summary = await run_peppol_health_check(session, now=NOW, log=logger)

    assert await alerts(session) == []
    assert (summary.sender_mails["failed"], summary.released) == (1, 1)
    paged = [r for r in sink if r["msg"] == "peppol health: sender mail failed, claim released for the next run"]
    assert (paged[0]["alert"], paged[0]["reason"]) == (True, "socket hang up")

  async def test_sends_the_digest_to_peppol_alert_recipients_instead_of_the_support_address_when_set(
    self, session: AsyncSession, acme: UUID, user: User, email_service: FakeEmailService, member_emails: MemberEmails, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "PEPPOL_ALERT_RECIPIENTS", "founder@example.test")
    await stuck_delivery(session, acme, user)
    await run_peppol_health_check(session, now=NOW, log=create_test_logger("test", []))
    assert [mail.to for mail in email_service.sent] == [["founder@example.test"]]

  async def test_releases_every_claim_and_mails_no_sender_when_the_team_digest_fails_so_nobody_is_mailed_twice(
    self, session: AsyncSession, acme: UUID, user: User, sequenced_email: Any, member_emails: MemberEmails
  ) -> None:
    email = sequenced_email([SendEmailResult(success=False, error="provider down")])
    await failed_delivery(session, acme, user)
    await stuck_delivery(session, acme, user)
    logger, sink = sink_logger()

    summary = await run_peppol_health_check(session, now=NOW, log=logger)

    assert len(email.sent) == 1
    assert member_emails.calls == []
    assert await alerts(session) == []
    assert (summary.digest, summary.released, summary.sender_mails) == ("failed", 2, {"sent": 0, "failed": 0, "noRecipient": 0})
    paged = [r for r in sink if r["msg"] == "peppol health: team digest failed, claims released for the next run"]
    assert (paged[0]["alert"], paged[0]["count"], paged[0]["reason"]) == (True, 2, "provider down")

  async def test_keeps_the_claim_when_the_sender_has_no_member_address_the_digest_already_told_the_team(
    self, session: AsyncSession, acme: UUID, user: User, email_service: FakeEmailService, member_emails: MemberEmails
  ) -> None:
    member_emails.answer = None
    delivery = await failed_delivery(session, acme, user)

    summary = await run_peppol_health_check(session, now=NOW, log=create_test_logger("test", []))

    assert len(email_service.sent) == 1
    assert await alerts(session) == [("delivery_failed", str(delivery["id"]), str(acme))]
    assert (summary.digest, summary.sender_mails, summary.released) == ("sent", {"sent": 0, "failed": 0, "noRecipient": 1}, 0)

  async def test_reports_a_delivery_the_access_point_never_answered_about_to_the_team_only(
    self, session: AsyncSession, acme: UUID, user: User, email_service: FakeEmailService, member_emails: MemberEmails
  ) -> None:
    stuck = await stuck_delivery(session, acme, user)
    # Outside the rule: no provider submission id, silent for under an hour, submitted before the 45-day horizon.
    await failed_delivery(
      session, acme, user, status="submitting", status_detail=None, terminal_at=None, provider=None, provider_submission_id=None, submitted_at=None
    )
    await failed_delivery(session, acme, user, status="submission_accepted", status_at=ago(59 * MINUTE), status_detail=None, terminal_at=None)
    await failed_delivery(
      session, acme, user, status="submission_accepted", status_at=ago(3 * HOUR), submitted_at=ago(46 * DAY), status_detail=None, terminal_at=None
    )

    summary = await run_peppol_health_check(session, now=NOW, log=create_test_logger("test", []))

    assert len(email_service.sent) == 1
    assert (
      f"Leverans utan svar från operatören | Acme AB ({acme}) | faktura 1043 (leverans {stuck['id']}) | 3 tim | ingen orsak angiven"
      in email_service.sent[0].text
    )
    # No failed invoice in this digest, so no word about a sender mail.
    assert "eget mejl" not in email_service.sent[0].text
    assert member_emails.calls == []
    assert summary.claimed["delivery_stuck"] == 1
    assert summary.found["delivery_stuck"] == 1

  async def test_reports_a_retryable_failure_nobody_retried_on_an_issued_invoice_to_the_team_only(
    self, session: AsyncSession, acme: UUID, user: User, email_service: FakeEmailService, member_emails: MemberEmails
  ) -> None:
    retry = await retry_stuck_delivery(session, acme, user)
    # Outside the rule: a draft invoice, a retry under an hour old, created before the 45-day horizon.
    common: dict[str, Any] = {"status": "retryable_failure", "terminal_at": None, "provider": None, "provider_submission_id": None, "submitted_at": None}
    await failed_delivery(session, acme, user, invoice_status="draft", status_at=ago(2 * HOUR), **common)
    await failed_delivery(session, acme, user, status_at=ago(30 * MINUTE), **common)
    await failed_delivery(session, acme, user, status_at=ago(2 * HOUR), **{**common, "created_at": ago(46 * DAY)})

    summary = await run_peppol_health_check(session, now=NOW, log=create_test_logger("test", []))

    assert len(email_service.sent) == 1
    assert (
      f"Tillfälligt fel som ingen skickat om | Acme AB ({acme}) | faktura 1044 (leverans {retry['id']}) | 2 tim | Qvalia answered 503"
      in email_service.sent[0].text
    )
    assert (summary.claimed["delivery_retry_stuck"], summary.found["delivery_retry_stuck"]) == (1, 1)

  async def test_reports_an_inbound_document_that_reached_no_company_claimed_without_a_company(
    self, session: AsyncSession, email_service: FakeEmailService, member_emails: MemberEmails
  ) -> None:
    document = await unrouted_document(session)
    # Outside the rule: under 30 minutes old, older than 30 days, routed.
    await insert_inbound(session, {}, provider_document_id="young", status="unrouted", created_at=ago(29 * MINUTE).isoformat())
    await insert_inbound(session, {}, provider_document_id="old", status="failed", created_at=ago(31 * DAY).isoformat())

    summary = await run_peppol_health_check(session, now=NOW, log=create_test_logger("test", []))

    assert await alerts(session) == [("inbound_unrouted", document["id"], None)]
    assert len(email_service.sent) == 1
    where = f"dokument {document['id']}, unrouted, mottagare 0007:5561234567, avsändare Leverantör AB"
    assert f"Inkommande dokument har fastnat | inget bolag | Invoice qv-123 ({where}) | 45 min | ingen orsak angiven" in email_service.sent[0].text
    assert summary.claimed["inbound_unrouted"] == 1

  async def test_reports_a_document_held_back_from_the_inbox_for_hours_which_was_only_ever_a_warning_in_the_log(
    self, session: AsyncSession, acme: UUID, email_service: FakeEmailService, member_emails: MemberEmails
  ) -> None:
    held = await held_document(session, acme, status="routed", last_error="awaiting owner member", created_at=ago(5 * HOUR))
    # Not before three hours: a hold is a state first, and the XML retry has its own page.
    await held_document(session, acme, provider_document_id="young", status="routed", last_error="awaiting xml", created_at=ago(3 * HOUR))
    # A week back, not the unrouted rule's 30 days: the first runs do not mail a month of old holds.
    await held_document(session, acme, provider_document_id="old", status="routed", last_error="awaiting xml", created_at=ago(7 * DAY + MINUTE))
    # Terminal rows ('xml unavailable' keeps the status routed) are paged by the inbound cron, not mailed again.
    await held_document(
      session, acme, provider_document_id="gone", status="routed", last_error="terminal: xml unavailable upstream after 3 attempts", created_at=ago(5 * HOUR)
    )

    summary = await run_peppol_health_check(session, now=NOW, log=create_test_logger("test", []))

    # The existing claim: one report per document, however many runs see it held.
    assert await alerts(session) == [("inbound_unrouted", held["id"], str(acme))]
    assert len(email_service.sent) == 1
    where = f"dokument {held['id']}, routed, mottagare 0007:5561234567, avsändare Leverantör AB"
    assert f"Inkommande dokument har fastnat | Acme AB ({acme}) | Invoice qv-123 ({where}) | 5 tim | awaiting owner member" in email_service.sent[0].text
    assert (summary.found["inbound_unrouted"], summary.claimed["inbound_unrouted"]) == (1, 1)

  async def test_reports_a_document_never_routed_archived_by_a_run_that_ended_before_routing_it(
    self, session: AsyncSession, email_service: FakeEmailService, member_emails: MemberEmails
  ) -> None:
    never_routed = await held_document(session, status="received", created_at=ago(4 * HOUR))
    summary = await run_peppol_health_check(session, now=NOW, log=create_test_logger("test", []))
    assert f"Invoice qv-123 (dokument {never_routed['id']}, received, mottagare 0007:5561234567" in email_service.sent[0].text
    assert summary.claimed["inbound_unrouted"] == 1

  async def test_lists_a_document_the_re_listing_found_from_before_its_delivery_window_held_for_a_person_to_decide(
    self, session: AsyncSession, email_service: FakeEmailService, member_emails: MemberEmails
  ) -> None:
    marker = "terminal: held for review, found again by the re-listing (received 2026-08-14)"
    recovered = await held_document(session, status="received", last_error=marker, created_at=ago(20 * MINUTE))
    summary = await run_peppol_health_check(session, now=NOW, log=create_test_logger("test", []))
    assert len(email_service.sent) == 1
    assert f"(dokument {recovered['id']}, received, mottagare 0007:5561234567" in email_service.sent[0].text
    assert marker in email_service.sent[0].text
    assert summary.claimed["inbound_unrouted"] == 1

  async def test_lists_every_new_problem_in_one_digest_per_run(
    self, session: AsyncSession, acme: UUID, user: User, email_service: FakeEmailService, member_emails: MemberEmails
  ) -> None:
    await failed_delivery(session, acme, user)
    await stuck_delivery(session, acme, user)
    await retry_stuck_delivery(session, acme, user)
    await unrouted_document(session)

    await run_peppol_health_check(session, now=NOW, log=create_test_logger("test", []))

    digests = [mail for mail in email_service.sent if "ops@example.test" in ([mail.to] if isinstance(mail.to, str) else mail.to)]
    assert len(digests) == 1
    assert digests[0].subject == f"{subject_prefix()} 4 nya Peppol-problem"
    assert len([line for line in digests[0].text.split("\n") if line.startswith("- ")]) == 4
    # Only the failed delivery has a sender mail.
    assert len([mail for mail in email_service.sent if mail.to == "owner@example.test"]) == 1

  async def test_skips_a_problem_an_earlier_run_claimed_before_claiming_so_it_is_never_mailed_again(
    self, session: AsyncSession, acme: UUID, user: User, email_service: FakeEmailService, member_emails: MemberEmails, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    delivery = await failed_delivery(session, acme, user)
    await claim_earlier(session, "delivery_failed", delivery["id"], acme)
    claims: list[Any] = []
    real = peppol_health._claim

    async def claim(session: AsyncSession, problems: list[Any]) -> list[Any]:
      claims.append(problems)
      return await real(session, problems)

    monkeypatch.setattr(peppol_health, "_claim", claim)

    summary = await run_peppol_health_check(session, now=NOW, log=create_test_logger("test", []))

    assert claims == []
    assert email_service.sent == []
    assert (summary.found["delivery_failed"], summary.claimed["delivery_failed"], summary.deferred) == (1, 0, 0)

  async def test_reads_each_rule_newest_first_with_a_fixed_row_limit_and_claims_at_most_50_new_problems_per_run_oldest_first(
    self, session: AsyncSession, acme: UUID, user: User, email_service: FakeEmailService, member_emails: MemberEmails, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    assert peppol_health.SCAN_LIMIT_PER_KIND == 500
    ids: list[str] = []
    for i in range(60):
      delivery = await failed_delivery(session, acme, user, terminal_at=ago((60 - i) * MINUTE), status_at=ago((60 - i) * MINUTE))
      ids.append(str(delivery["id"]))
    claimed_batches: list[list[str]] = []

    async def claim(session: AsyncSession, problems: list[Any]) -> list[Any]:
      claimed_batches.append([problem.ref_id for problem in problems])
      return []

    monkeypatch.setattr(peppol_health, "_claim", claim)

    summary = await run_peppol_health_check(session, now=NOW, log=create_test_logger("test", []))

    # Oldest first: ids[0] is the oldest failure.
    assert claimed_batches == [ids[:50]]
    assert (summary.found["delivery_failed"], summary.deferred) == (60, 10)

  async def test_raises_mailing_nothing_when_the_claim_cannot_be_written(
    self, session: AsyncSession, acme: UUID, user: User, email_service: FakeEmailService, member_emails: MemberEmails
  ) -> None:
    await failed_delivery(session, acme, user)
    await refuse_statement(session, "peppol_alerts", when="INSERT", condition="true", sqlstate="42501", message="permission denied")
    with pytest.raises(RuntimeError, match="Failed to claim Peppol alerts: permission denied"):
      await run_peppol_health_check(session, now=NOW, log=create_test_logger("test", []))
    assert email_service.sent == []


class TestGetPeppolAlertRecipients:
  def test_uses_peppol_alert_recipients_comma_separated_dropping_blanks_and_non_addresses(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "PEPPOL_ALERT_RECIPIENTS", " a@example.test, ,nope, b@example.test ")
    assert get_peppol_alert_recipients() == ["a@example.test", "b@example.test"]

  def test_falls_back_to_the_support_address_when_unset_or_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
    assert get_peppol_alert_recipients() == ["ops@example.test"]
    monkeypatch.setattr(settings, "PEPPOL_ALERT_RECIPIENTS", " , ")
    assert get_peppol_alert_recipients() == ["ops@example.test"]
