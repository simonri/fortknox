"""A recording email service and recorders for channels' email-change claim stubs, shared by the auth mail tests."""

from typing import Any
from uuid import UUID

import pytest
from api.mail import service as mail_service
from api.mailer import service as mailer_service
from api.mailer.service import SendEmailOptions, SendEmailResult
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class Mailer:
  def __init__(self) -> None:
    self.sent: list[SendEmailOptions] = []
    self.result = SendEmailResult(success=True, message_id="msg-1")

  async def send_email(self, options: SendEmailOptions) -> SendEmailResult:
    self.sent.append(options)
    return self.result

  def is_configured(self) -> bool:
    return True


@pytest.fixture
def mailer(monkeypatch: pytest.MonkeyPatch) -> Mailer:
  recorder = Mailer()
  monkeypatch.setattr(mailer_service, "_email_service", recorder)
  return recorder


class Claims:
  """claim_email_change_request / release_email_change_request / sync_profile_email in place of channels' stubs,
  recording the order of calls with the mails sent."""

  def __init__(self, mailer: Mailer) -> None:
    self.mailer = mailer
    self.answer: bool | BaseException = True
    self.calls: list[tuple[str, Any]] = []

  async def claim(self, session: AsyncSession, user_id: UUID | None, email: str, window_seconds: int) -> bool:
    self.calls.append(("claim", {"email": email, "window_seconds": window_seconds, "mails_sent_before": len(self.mailer.sent)}))
    if isinstance(self.answer, BaseException):
      raise self.answer
    return self.answer

  async def release(self, session: AsyncSession, user_id: UUID | None) -> None:
    self.calls.append(("release", user_id))

  async def sync_profile_email(self, session: AsyncSession, user_id: UUID, email: str | None) -> None:
    # sync_profile_email's body: profiles.email follows the login address.
    await session.execute(text("UPDATE profiles SET email = :e WHERE id = :u"), {"e": email, "u": user_id})

  def names(self) -> list[str]:
    return [name for name, _ in self.calls]


@pytest.fixture
def claims(monkeypatch: pytest.MonkeyPatch, mailer: Mailer) -> Claims:
  recorder = Claims(mailer)
  monkeypatch.setattr(mail_service, "claim_email_change_request", recorder.claim)
  monkeypatch.setattr(mail_service, "release_email_change_request", recorder.release)
  monkeypatch.setattr(mail_service, "sync_profile_email", recorder.sync_profile_email)
  return recorder
