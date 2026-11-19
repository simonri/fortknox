"""Port of src/extensions/general/enable-banking/__tests__/sync-filter.test.ts (2 cases): POST /sync refuses a connection
that is not active and one whose every account is deselected, before any bank call. The TS answered the connection
read from a mocked supabase chain; here the row is inserted and the accounts-route Harness replaces
syncAccountTransactions (it must not be reached)."""

from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.tests.banking.enable_banking_harness import Gates, body_of, make_ctx, make_request, route
from api.tests.banking.enable_banking_harness import gates as gates
from api.tests.banking.test_enable_banking_accounts_route import Harness
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SYNC = route("POST", "/sync")


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch, gates: Gates, session: AsyncSession, company: UUID, user: User) -> Harness:
  return Harness(monkeypatch, session, company, user)


async def sync(h: Harness, connection_id: str) -> Any:
  ctx, _, _ = make_ctx(h.session, h.company, h.user.id)
  return await SYNC(make_request("POST", "/sync", {"connection_id": connection_id}), ctx)


class TestSyncAccountFiltering:
  async def test_returns_400_when_status_is_pending_selection(self, h: Harness) -> None:
    connection_id = await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await sync(h, connection_id)
    assert res.status_code == 400
    assert "not active" in body_of(res)["error"].lower()
    assert h.sync_calls == []

  async def test_returns_400_when_every_account_is_disabled(self, h: Harness) -> None:
    connection_id = await h.connection(
      status="active",
      accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": False}, {"uid": "acc-2", "currency": "SEK", "enabled": False}],
    )
    res = await sync(h, connection_id)
    assert res.status_code == 400
    assert "inga konton är valda" in body_of(res)["error"].lower()
    assert h.sync_calls == []
