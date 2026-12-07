"""Fixtures shared by the events tests: a user and company, webhooks and deliveries."""

import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.logger import LogRecord
from api.tests.fixtures.pg import insert_company, insert_user
from api.webhooks import dispatch_kick
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class Tenant:
  user_id: UUID
  company_id: UUID


@pytest_asyncio.fixture
async def tenant(session: AsyncSession) -> Tenant:
  user_id = await insert_user(session)
  return Tenant(user_id=user_id, company_id=await insert_company(session, user_id))


async def insert_webhook(
  session: AsyncSession,
  company_id: UUID,
  *,
  event_type: str = "invoice.paid",
  url: str = "https://receiver.example.com/hook",
  secret: str = "whsec_test",
  verified: bool = True,
  grace_ends_at: datetime | None = None,
  active: bool = True,
  name: str = "Bokföring",
  event_types: list[str] | None = None,
) -> UUID:
  """`event_types` None leaves the list to the sync trigger (ARRAY[event_type]), as a writer of only the legacy column."""
  webhook_id = uuid4()
  await session.execute(
    text(
      "INSERT INTO webhooks (id, company_id, event_type, event_types, webhook_url, secret, name, active) "  # noqa: ISC002
      "VALUES (:id, :company_id, :event_type, CAST(:event_types AS text[]), :url, :secret, :name, :active)"
    ),
    {
      "id": webhook_id,
      "company_id": company_id,
      "event_type": event_type,
      "event_types": event_types,
      "url": url,
      "secret": secret,
      "name": name,
      "active": active,
    },
  )
  # Verification columns are written after the insert, as the server records outcomes.
  await session.execute(
    text("UPDATE webhooks SET verified_at = CASE WHEN :verified THEN now() ELSE NULL END, verification_grace_ends_at = :grace WHERE id = :id"),
    {"id": webhook_id, "verified": verified, "grace": grace_ends_at},
  )
  return webhook_id


async def insert_delivery(
  session: AsyncSession,
  company_id: UUID,
  webhook_id: UUID | None,
  *,
  status: str = "pending",
  attempts: int = 0,
  next_attempt_at: datetime | None = None,
  event_type: str = "invoice.paid",
  payload: Any = None,
  updated_at: datetime | None = None,
) -> UUID:
  delivery_id = uuid4()
  await session.execute(
    text(
      "INSERT INTO webhook_deliveries (id, webhook_id, company_id, event_type, payload, api_version, status, attempts, next_attempt_at, request_id) "  # noqa: ISC002
      "VALUES (:id, :webhook_id, :company_id, :event_type, CAST(:payload AS jsonb), '2026-05-12', :status, :attempts, COALESCE(:next, now()), 'req_test')"
    ),
    {
      "id": delivery_id,
      "webhook_id": webhook_id,
      "company_id": company_id,
      "event_type": event_type,
      "payload": json.dumps(payload if payload is not None else {"id": "inv-1"}),
      "status": status,
      "attempts": attempts,
      "next": next_attempt_at,
    },
  )
  if updated_at is not None:
    await set_updated_at(session, delivery_id, updated_at)
  return delivery_id


async def set_updated_at(session: AsyncSession, delivery_id: UUID, updated_at: datetime) -> None:
  """Back-date updated_at past the triggers (the BEFORE UPDATE stamp, the terminal-row immutability)."""
  await session.execute(text("ALTER TABLE webhook_deliveries DISABLE TRIGGER USER"))
  await session.execute(text("UPDATE webhook_deliveries SET updated_at = :u WHERE id = :id"), {"u": updated_at, "id": delivery_id})
  await session.execute(text("ALTER TABLE webhook_deliveries ENABLE TRIGGER USER"))


async def delivery_row(session: AsyncSession, delivery_id: UUID) -> Any:
  return (await session.execute(text("SELECT * FROM webhook_deliveries WHERE id = :id"), {"id": delivery_id})).one()


class LogCapture:
  """Records of a module's create_logger logger."""

  def __init__(self) -> None:
    self.records: list[LogRecord] = []

  def at(self, level: str) -> list[LogRecord]:
    return [r for r in self.records if r["level"] == level]

  def messages(self, level: str | None = None) -> list[str]:
    return [r["msg"] for r in self.records if level is None or r["level"] == level]


def capture_log(monkeypatch: pytest.MonkeyPatch, module: Any) -> LogCapture:
  from api.common.logger import create_test_logger

  capture = LogCapture()
  monkeypatch.setattr(module, "log", create_test_logger(module.log.module, capture.records))
  return capture


@pytest.fixture(autouse=True)
def _reset_kick() -> Iterator[None]:
  dispatch_kick.reset_kick_state_for_tests()
  yield
  dispatch_kick.reset_kick_state_for_tests()
