"""Port of src/extensions/general/enable-banking/__tests__/sunset-refusal.test.ts (3 cases): POST /sync after the Enable
Banking feed is over, before it is, and when Enable Banking refuses the application's own credentials. The connection is a
real row; "no write" is that the row reads the same afterwards."""

from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.open_banking.api_client import PROVIDER_CREDENTIALS_REFUSED_MESSAGE, ProviderCredentialError
from api.settings import settings
from api.tests.banking.enable_banking_harness import Gates, body_of
from api.tests.banking.enable_banking_harness import gates as gates
from api.tests.banking.test_enable_banking_accounts_route import Harness, sync_result
from api.tests.banking.test_enable_banking_error_status_retry import Spies, sync
from api.transactions.bank_feed_switch_campaign import ENABLE_BANKING_SUNSET_MESSAGE
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch, gates: Gates, session: AsyncSession, company: UUID, user: User) -> Harness:
  harness = Harness(monkeypatch, session, company, user)
  harness.spies = Spies(monkeypatch, harness.order)  # type: ignore[attr-defined]
  return harness


async def connection(h: Harness) -> tuple[str, dict[str, Any]]:
  connection_id = await h.connection(status="active", bank_name="Swedbank", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
  return connection_id, await stored(h, connection_id)


async def stored(h: Harness, connection_id: str) -> dict[str, Any]:
  return dict((await h.session.execute(text("SELECT * FROM bank_connections WHERE id = :id"), {"id": connection_id})).mappings().one())


class TestSyncAtTheEnableBankingSunset:
  async def test_answers_410_with_the_swedish_sentence_and_the_switch_link_without_a_provider_call_or_a_write(
    self, h: Harness, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "OPENPAYMENTS_SWITCH_DEADLINE", "2026-01-01")
    connection_id, before = await connection(h)
    res = await sync(h, connection_id)
    assert res.status_code == 410
    assert body_of(res) == {
      "error": ENABLE_BANKING_SUNSET_MESSAGE,
      "code": "ENABLE_BANKING_SUNSET",
      "retryable": False,
      "connection_id": connection_id,
      "switch_url": f"/settings/connections?bank_connect_switch={connection_id}",
    }
    assert h.sync_calls == []
    assert h.spies.holds == []  # type: ignore[attr-defined]
    assert await stored(h, connection_id) == before

  async def test_syncs_as_before_while_the_deadline_is_ahead(self, h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OPENPAYMENTS_SWITCH_DEADLINE", "2099-01-01")
    h.sync_result = sync_result(imported=1)
    connection_id, _ = await connection(h)
    assert (await sync(h, connection_id)).status_code == 200
    assert len(h.sync_calls) == 1

  async def test_answers_a_retryable_503_and_leaves_the_row_alone_when_the_application_credentials_are_refused(self, h: Harness) -> None:
    h.sync_error = ProviderCredentialError(401, '{"error":"Unauthorized"}')
    connection_id, before = await connection(h)
    res = await sync(h, connection_id)
    assert res.status_code == 503
    assert body_of(res) == {
      "error": PROVIDER_CREDENTIALS_REFUSED_MESSAGE,
      "code": "BANK_PROVIDER_UNAVAILABLE",
      "retryable": True,
      "connection_id": connection_id,
    }
    # No status flip, no error_message: the consent is not the problem.
    assert h.persist_calls == []
    assert await stored(h, connection_id) == before
