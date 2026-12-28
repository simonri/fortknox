"""Port of src/extensions/general/cloud-backup/lib/__tests__/backup-alert.test.ts. The company is real; the mail service is
a stand-in, and so is the member lookup until channels ports it."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.backup import alert
from api.backup.alert import ALERT_FAILURE_THRESHOLD, ALERT_THROTTLE, BackupAlertInput, BackupAlertKind, send_backup_failure_alert, should_send_backup_alert
from api.backup.schedule import iso
from api.mailer.service import SendEmailOptions, SendEmailResult
from api.models.user import User
from api.notifications import service as notifications_service
from api.tests.import_export.arcim import Fakes, LogSpy
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 7, 12, 4, tzinfo=UTC)


class TestWhen:
  @pytest.mark.parametrize(
    ("kind", "failures", "alerts"),
    [("needs_reauth", 1, True), ("repeated_failures", ALERT_FAILURE_THRESHOLD - 1, False), ("repeated_failures", ALERT_FAILURE_THRESHOLD, True)],
  )
  def test_a_dead_connection_at_once_and_failures_from_the_third(self, kind: BackupAlertKind, failures: int, alerts: bool) -> None:
    assert should_send_backup_alert(kind, failures, None, NOW) is alerts

  @pytest.mark.parametrize(("kind", "failures"), [("needs_reauth", 0), ("repeated_failures", 10)])
  def test_at_most_once_a_week(self, kind: BackupAlertKind, failures: int) -> None:
    minute = timedelta(minutes=1)
    assert not should_send_backup_alert(kind, failures, iso(NOW - ALERT_THROTTLE + minute), NOW)
    assert should_send_backup_alert(kind, failures, iso(NOW - ALERT_THROTTLE - minute), NOW)


class Mailbox:
  def __init__(self) -> None:
    self.configured = True
    self.answer: SendEmailResult | Exception = SendEmailResult(success=True)
    self.sent: list[SendEmailOptions] = []

  def is_configured(self) -> bool:
    return self.configured

  async def send_email(self, options: SendEmailOptions) -> SendEmailResult:
    self.sent.append(options)
    if isinstance(self.answer, Exception):
      raise self.answer
    return self.answer


@pytest.fixture
def mailbox(monkeypatch: pytest.MonkeyPatch) -> Mailbox:
  mailbox = Mailbox()
  monkeypatch.setattr(alert, "get_email_service", lambda: mailbox)
  return mailbox


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
  fakes = Fakes(monkeypatch)
  fakes.patch(notifications_service, "resolve_member_email", "emil@example.com")
  return fakes


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> LogSpy:
  spy = LogSpy()
  monkeypatch.setattr(alert, "log", spy)
  return spy


def failure(company: UUID, user: User, **over: Any) -> BackupAlertInput:
  given = {
    "provider_label": "Google Drive",
    "kind": "repeated_failures",
    "consecutive_failures": 3,
    "error_message": "Drive quota exceeded",
    "origin": "https://app.test",
  }
  return BackupAlertInput(company_id=company, user_id=user.id, **{**given, **over})


@pytest.mark.asyncio
class TestMail:
  @pytest_asyncio.fixture(autouse=True)
  async def _named(self, session: AsyncSession, company: UUID, user: User) -> None:
    await session.execute(
      text("""INSERT INTO company_settings (user_id, company_id, company_name) VALUES (:u, :c, 'Testbolag AB')
      ON CONFLICT (company_id) DO UPDATE SET company_name = EXCLUDED.company_name"""),
      {"u": user.id, "c": company},
    )

  async def test_nothing_without_a_mail_service(self, session: AsyncSession, company: UUID, user: User, mailbox: Mailbox, fakes: Fakes) -> None:
    mailbox.configured = False
    assert await send_backup_failure_alert(session, failure(company, user)) is False
    assert (mailbox.sent, fakes.resolve_member_email.calls) == ([], [])

  async def test_nothing_to_someone_who_left_the_company(self, session: AsyncSession, company: UUID, user: User, mailbox: Mailbox, fakes: Fakes) -> None:
    fakes.resolve_member_email.answer = None
    assert await send_backup_failure_alert(session, failure(company, user)) is False
    assert (mailbox.sent, fakes.resolve_member_email.args) == ([], [(company, user.id)])

  @pytest.mark.needs_stub("api.notifications.service.resolve_member_email")
  async def test_finds_the_member_itself(self, session: AsyncSession, company: UUID, user: User, mailbox: Mailbox) -> None:
    assert await send_backup_failure_alert(session, failure(company, user)) is True
    assert mailbox.sent[0].to == user.email
    stranger = BackupAlertInput(company, uuid4(), "Google Drive", "needs_reauth", 1, None, "https://app.test")
    assert await send_backup_failure_alert(session, stranger) is False

  async def test_repeated_failures_say_how_many_and_why(self, session: AsyncSession, company: UUID, user: User, mailbox: Mailbox, fakes: Fakes) -> None:
    assert await send_backup_failure_alert(session, failure(company, user)) is True
    [mail] = mailbox.sent
    assert (mail.to, mail.subject) == ("emil@example.com", "Säkerhetskopieringen till Google Drive misslyckas")
    assert mail.text is not None
    assert mail.text.split("\n\n") == [
      "Den automatiska säkerhetskopieringen för Testbolag AB till Google Drive har misslyckats 3 nätter i rad.",
      "Senaste fel: Drive quota exceeded",
      "Kontrollera anslutningen under Importera/Exportera.",
      "",
      "https://app.test/import#cloud-backup",
    ]
    assert mail.html.startswith("<p>Den automatiska säkerhetskopieringen för Testbolag AB till")
    assert mail.html.endswith('<p><a href="https://app.test/import#cloud-backup">Öppna säkerhetskopiering</a></p>')

  async def test_a_dead_connection_asks_to_reconnect(self, session: AsyncSession, company: UUID, user: User, mailbox: Mailbox, fakes: Fakes) -> None:
    given = failure(company, user, kind="needs_reauth", error_message=None, provider_label="Dropbox")
    assert await send_backup_failure_alert(session, given) is True
    [mail] = mailbox.sent
    assert mail.subject == "Säkerhetskopieringen till Dropbox är pausad"
    assert mail.text is not None
    assert "åtkomsten till ditt Dropbox-konto har gått ut eller återkallats." in mail.text
    assert "Koppla om Dropbox för att återuppta säkerhetskopieringen." in mail.text

  async def test_a_grant_without_drive_asks_to_tick_the_box(self, session: AsyncSession, company: UUID, user: User, mailbox: Mailbox, fakes: Fakes) -> None:
    await send_backup_failure_alert(session, failure(company, user, kind="needs_reauth", error_message=None, reauth_reason="missing_scope"))
    [mail] = mailbox.sent
    assert mail.subject == "Säkerhetskopieringen till Google Drive är pausad"
    assert mail.text is not None
    assert "vi har ingen behörighet att spara filer i ditt Google Drive, eftersom rutan för Google Drive inte var ikryssad" in mail.text
    assert "kryssa i rutan för Google Drive när Google frågar." in mail.text
    assert "gått ut eller återkallats" not in mail.text

  @pytest.mark.parametrize("answer", [SendEmailResult(success=False, error="smtp down"), RuntimeError("smtp down")])
  async def test_a_mail_that_fails_never_raises(
    self, session: AsyncSession, company: UUID, user: User, mailbox: Mailbox, fakes: Fakes, log: LogSpy, answer: Any
  ) -> None:
    mailbox.answer = answer
    assert await send_backup_failure_alert(session, failure(company, user)) is False
    [(_, about)] = log.of("warn")
    assert about == {"companyId": str(company), "error": "smtp down"}

  async def test_escapes_the_error_in_the_html(self, session: AsyncSession, company: UUID, user: User, mailbox: Mailbox, fakes: Fakes) -> None:
    await send_backup_failure_alert(session, failure(company, user, error_message="<script>alert(1)</script>"))
    [mail] = mailbox.sent
    assert "<script>" not in mail.html
    assert "&lt;script&gt;" in mail.html
