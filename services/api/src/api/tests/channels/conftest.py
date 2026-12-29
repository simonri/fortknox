"""Shared pieces of the channels tests: a fake Resend REST API and the email extension's logger."""

from collections.abc import Iterator
from typing import Any
from uuid import UUID

import pytest
from api.integrations.registry import extension_registry
from api.mail import sending_domains
from api.mail.email_extension import email_extension
from api.settings import settings
from api.supplier_invoices.resend_inbound import ResendResult
from api.tests.banking.enable_banking_harness import RecordingLog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type Answer = ResendResult | Exception


class FakeResend:
  """resend_request answering what a case queued per operation; the last answer of an operation repeats."""

  def __init__(self) -> None:
    self.answers: dict[str, list[Answer]] = {"create": [], "get": [], "verify": [], "remove": []}
    self.calls: list[tuple[str, str | None, Any]] = []

  def on(self, operation: str, *answers: Answer) -> None:
    self.answers[operation] = list(answers)

  def called(self, operation: str) -> list[tuple[str | None, Any]]:
    return [(domain_id, body) for op, domain_id, body in self.calls if op == operation]

  async def request(self, method: str, path: str, *, json: Any = None, **_: Any) -> ResendResult:
    parts = path.strip("/").split("/")
    assert parts[0] == "domains", path
    operation = {("POST", 1): "create", ("GET", 2): "get", ("POST", 3): "verify", ("DELETE", 2): "remove"}[(method, len(parts))]
    assert operation != "verify" or parts[2] == "verify"
    self.calls.append((operation, parts[1] if len(parts) > 1 else None, json))
    queued = self.answers[operation]
    assert queued, f"unexpected Resend call: {method} {path}"
    answer = queued.pop(0) if len(queued) > 1 else queued[0]
    if isinstance(answer, Exception):
      raise answer
    return answer


@pytest.fixture
def resend(monkeypatch: pytest.MonkeyPatch) -> FakeResend:
  fake = FakeResend()
  monkeypatch.setattr(sending_domains, "resend_request", fake.request)
  monkeypatch.setattr(settings, "MAIL_FROM", "Fortknox <noreply@platform.example>")
  monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "inbox.platform.example")
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "https://app.platform.example")
  return fake


@pytest.fixture
def domain_log(monkeypatch: pytest.MonkeyPatch) -> RecordingLog:
  recorder = RecordingLog()
  monkeypatch.setattr(sending_domains, "log", recorder)
  return recorder


@pytest.fixture
def email_registered() -> Iterator[None]:
  """The email extension in the registry for cases through the dispatcher: the core-only run does not load it."""
  if extension_registry.get(email_extension.id) is not None:
    yield
    return
  extension_registry.register(email_extension)
  try:
    yield
  finally:
    extension_registry.unregister(email_extension.id)


async def insert_domain(session: AsyncSession, company_id: UUID, **over: Any) -> dict[str, Any]:
  """A company_sending_domains row, as the server writes it (no session user: the tenant guard is off)."""
  values = {"company_id": company_id, "domain": "hansbolag.example", "status": "pending", "resend_domain_id": "rd_1", **over}
  async with session.begin_nested():
    user = await session.scalar(text("SELECT current_setting('app.user_id', true)"))
    await session.execute(text("SELECT set_config('app.user_id', '', true)"))
    columns = ", ".join(values)
    row = (
      await session.execute(text(f"INSERT INTO company_sending_domains ({columns}) VALUES ({', '.join(f':{c}' for c in values)}) RETURNING *"), values)
    ).mappings()
    inserted = dict(row.one())
    await session.execute(text("SELECT set_config('app.user_id', :u, true)"), {"u": user or ""})
  return inserted


async def domain_row(session: AsyncSession, company_id: UUID) -> dict[str, Any] | None:
  row = (await session.execute(text("SELECT * FROM company_sending_domains WHERE company_id = :c"), {"c": company_id})).mappings().one_or_none()
  return dict(row) if row is not None else None
