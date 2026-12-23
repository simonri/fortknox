"""Port of src/app/api/extensions/enable-banking/health-probe/cron/__tests__/route.test.ts (10): the daily session health
probe, now the `open_banking.health_probe` actor (run_health_probe).

The TS mocked the service-role client (candidates in, updates recorded) and probeSessionHealth. Here the candidates
are bank_connections rows, an update is the stored row, and probe_session_health is faked. A disabled
extension is skipped by the cron context (require_extension) instead of answering a response.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.common.cron_context import CronContext
from api.integrations.registry import extension_registry
from api.models.user import User
from api.open_banking import api_client, jobs
from api.settings import settings
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

pytestmark = pytest.mark.asyncio


@pytest.fixture
def probes(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  """probe_session_health's answers, in order (the last repeats), and the sessions it was asked about."""
  calls: list[Any] = []
  answers: list[Any] = ["unknown"]

  async def probe(session_id: str) -> str:
    calls.append(session_id)
    answer = answers.pop(0) if len(answers) > 1 else answers[0]
    if isinstance(answer, BaseException):
      raise answer
    return answer

  monkeypatch.setattr(api_client, "probe_session_health", probe)
  monkeypatch.setattr(extension_registry, "get", lambda ext_id: {"id": ext_id})
  calls.append(answers)  # calls[0] is the answer queue
  return calls


def answer(probes: list[Any], *values: Any) -> None:
  probes[0][:] = list(values)


async def connection(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  values: dict[str, Any] = {"user_id": user.id, "company_id": company, "bank_name": "TestBank", "session_id": "sess-1", "status": "active", **columns}
  cols = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  return (await session.execute(text(f"INSERT INTO bank_connections ({cols}) VALUES ({params}) RETURNING id"), values)).scalar_one()


async def row(session: AsyncSession, connection_id: UUID) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT status, error_message FROM bank_connections WHERE id = :id"), {"id": connection_id})).mappings().one())


async def run(session: AsyncSession) -> dict[str, Any]:
  return await jobs.run_health_probe(session, CronContext(request_id="cron_test", log=get_logger("test")))


class TestHealthProbe:
  async def test_answers_skipped_when_the_extension_is_not_enabled(self, probes: list[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extension_registry, "get", lambda _ext_id: None)
    assert await jobs.run_health_probe_cron() == {"skipped": True, "reason": "extension_disabled", "processed": 0}
    assert probes[1:] == []

  async def test_stays_home_once_the_enable_banking_feed_has_ended(
    self, session: AsyncSession, company: UUID, user: User, probes: list[Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "OPENPAYMENTS_SWITCH_DEADLINE", "2026-01-01")
    conn = await connection(session, company, user)
    answer(probes, "dead")
    assert await run(session) == {"sunset": True, "candidates": 0, "sessions": 0, "probed": 0, "probedDead": 0, "probeResults": []}
    assert probes[1:] == []
    assert (await row(session, conn))["status"] == "active"

  async def test_leaves_an_open_payments_connection_alone(self, session: AsyncSession, company: UUID, user: User, probes: list[Any]) -> None:
    """Not a TS case: its client mock had no aggregator filter to check. An Open Payments consent id is not a session."""
    conn = await connection(session, company, user, aggregator="open_payments", bic="ESSESESS")
    answer(probes, "dead")
    assert (await run(session))["candidates"] == 0
    assert probes[1:] == []
    assert (await row(session, conn))["status"] == "active"

  async def test_expires_a_connection_whose_session_the_bank_has_killed(self, session: AsyncSession, company: UUID, user: User, probes: list[Any]) -> None:
    conn = await connection(session, company, user)
    answer(probes, "dead")
    result = await run(session)
    assert result["probedDead"] == 1
    assert await row(session, conn) == {"status": "expired", "error_message": api_client.REAUTH_REQUIRED_MESSAGE}

  async def test_expires_every_company_sharing_one_dead_session_on_a_single_probe(
    self, session: AsyncSession, company: UUID, user: User, probes: list[Any]
  ) -> None:
    other = await make_company(session, user, name="Annat AB", active=False)
    first = await connection(session, company, user)
    second = await connection(session, other, user)
    answer(probes, "dead")
    result = await run(session)
    assert probes[1:] == ["sess-1"]
    assert result["probedDead"] == 2
    assert [(await row(session, c))["status"] for c in (first, second)] == ["expired", "expired"]

  async def test_probes_a_connection_parked_in_pending_selection(self, session: AsyncSession, company: UUID, user: User, probes: list[Any]) -> None:
    conn = await connection(session, company, user, status="pending_selection")
    answer(probes, "dead")
    await run(session)
    assert probes[1:] == ["sess-1"]
    assert (await row(session, conn))["status"] == "expired"

  async def test_leaves_the_connection_alone_when_the_probe_is_inconclusive(self, session: AsyncSession, company: UUID, user: User, probes: list[Any]) -> None:
    conn = await connection(session, company, user)
    answer(probes, "unknown")
    await run(session)
    assert (await row(session, conn))["status"] == "active"

  async def test_leaves_the_connection_alone_when_the_session_is_alive(self, session: AsyncSession, company: UUID, user: User, probes: list[Any]) -> None:
    conn = await connection(session, company, user)
    answer(probes, "alive")
    await run(session)
    assert (await row(session, conn))["status"] == "active"

  async def test_does_not_probe_a_session_a_recent_sync_proved_alive_through_any_of_its_companies(
    self, session: AsyncSession, company: UUID, user: User, probes: list[Any]
  ) -> None:
    other = await make_company(session, user, name="Annat AB", active=False)
    await connection(session, other, user)
    await connection(session, company, user, last_synced_at=datetime.now(UTC) - timedelta(hours=1))
    await run(session)
    assert probes[1:] == []

  async def test_probes_a_session_whose_last_sync_is_more_than_a_day_old(self, session: AsyncSession, company: UUID, user: User, probes: list[Any]) -> None:
    await connection(session, company, user, last_synced_at=datetime.now(UTC) - timedelta(hours=30))
    await run(session)
    assert probes[1:] == ["sess-1"]

  async def test_keeps_probing_after_one_session_fails(self, session: AsyncSession, company: UUID, user: User, probes: list[Any]) -> None:
    await connection(session, company, user, session_id="sess-1")
    await connection(session, company, user, session_id="sess-2")
    answer(probes, RuntimeError("network"), "dead")
    result = await run(session)
    assert (result["probed"], result["probedDead"]) == (2, 1)


class TestHealthProbeCommitsPerGroup:
  """Not ported from the TS: there each expiry UPDATE and the notification stamp were their own committed request.
  A database error inside the consent mail must not abort the run's transaction and undo every later expiry."""

  async def test_a_failed_notification_read_does_not_undo_later_groups_expiries(
    self, session: AsyncSession, company: UUID, user: User, probes: list[Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.transactions import bank_consent_expiry_notification as notification

    class _Mail:
      def is_configured(self) -> bool:
        return True

      async def send_email(self, _options: Any) -> None:
        return None

    monkeypatch.setattr(notification.settings, "BANK_CONSENT_EXPIRY_EMAILS", "true")
    monkeypatch.setattr(notification, "get_email_service", lambda: _Mail())
    real_text = notification.text
    monkeypatch.setattr(notification, "text", lambda sql: real_text(sql.replace("FROM users", "FROM no_such_users_table")))

    first = await connection(session, company, user, session_id="sess-1")
    second = await connection(session, company, user, session_id="sess-2")
    answer(probes, "dead")
    result = await run(session)
    assert result["probedDead"] == 2
    assert [(await row(session, c))["status"] for c in (first, second)] == ["expired", "expired"]
