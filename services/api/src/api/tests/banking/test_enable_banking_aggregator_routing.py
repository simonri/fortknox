"""Port of src/extensions/general/enable-banking/__tests__/aggregator-routing.test.ts (6 cases): an Open Payments connection
(bank_connections.aggregator = 'open_payments') never reaches Enable Banking: not synced, reconfigured, renewed or revoked
through this integration.

The TS pinned the filter on a stand-in table; here the Open Payments row is a real one of the test company, so each answer
is the database's. Enable Banking's own calls are recorded and must not happen.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.auth import bank_session_revocation as revocation
from api.mcp import service as mcp_service
from api.models.user import User
from api.open_banking import api_client, sync
from api.open_banking.session_sharing import find_reusable_sessions
from api.open_banking.trigger_sync import trigger_connection_sync
from api.tests.banking.conftest import make_company
from api.tests.banking.enable_banking_harness import Gates, RecordingLog, make_ctx, make_request, route
from api.tests.banking.enable_banking_harness import gates as gates
from api.tests.banking.test_enable_banking_connect_route import connections, insert_connection
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ACCOUNTS = [{"uid": "ACC003", "currency": "SEK", "enabled": True, "iban": "SE8050000000052131234567"}]


async def open_payments(session: AsyncSession, company: UUID, user: User, **columns: Any) -> str:
  return await insert_connection(
    session,
    company,
    user,
    status="active",
    bank_name="SEB",
    aggregator="open_payments",
    bic="SWEDSESS",
    provider="open_payments",
    session_id="consent-1",
    accounts_data=ACCOUNTS,
    **columns,
  )


class World:
  def __init__(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User, connection: str) -> None:
    self.session, self.company, self.user, self.connection = session, company, user, connection
    self.provider: list[str] = []

    def record(name: str) -> Any:
      async def called(*_: Any, **__: Any) -> None:
        self.provider.append(name)

      return called

    monkeypatch.setattr(sync, "sync_account_transactions", record("sync"))
    monkeypatch.setattr(api_client, "start_authorization", record("start"))
    monkeypatch.setattr(api_client, "delete_session", record("delete"))
    monkeypatch.setattr(mcp_service, "disconnect_bank_connection", record("disconnect"))
    monkeypatch.setattr(revocation, "claim_bank_session_revocation", record("claim"))

  async def call(self, method: str, path: str, body: dict[str, Any]) -> int:
    ctx, _, _ = make_ctx(self.session, self.company, self.user.id)
    return (await route(method, path)(make_request(method, path, {"connection_id": self.connection, **body}), ctx)).status_code

  async def row(self) -> dict[str, Any]:
    [row] = await connections(self.session, self.company)
    return row


@pytest_asyncio.fixture
async def w(monkeypatch: pytest.MonkeyPatch, gates: Gates, session: AsyncSession, company: UUID, user: User) -> World:
  return World(monkeypatch, session, company, user, await open_payments(session, company, user))


class TestEnableBankingNeverHandlesAnOpenPaymentsConnection:
  @pytest.mark.parametrize(
    ("method", "path", "body"),
    [
      ("POST", "/sync", {}),
      ("POST", "/connect", {}),
      ("PATCH", "/accounts", {"enabled_uids": ["ACC003"]}),
      ("DELETE", "/disconnect", {}),
    ],
  )
  async def test_the_route_answers_404_and_nothing_reaches_enable_banking(self, w: World, method: str, path: str, body: dict[str, Any]) -> None:
    before = await w.row()
    assert await w.call(method, path, body) == 404
    assert w.provider == []
    assert await w.row() == before

  async def test_the_agent_triggered_sync_reports_not_found_so_the_core_open_payments_runner_can_take_it(self, w: World) -> None:
    result = await trigger_connection_sync(
      w.session, {"companyId": str(w.company), "userId": str(w.user.id), "connectionId": w.connection, "log": RecordingLog()}
    )
    assert result == {"ok": False, "code": "NOT_FOUND", "connection_id": w.connection}
    assert w.provider == []

  async def test_never_offers_an_open_payments_consent_for_session_sharing(self, session: AsyncSession, company: UUID, user: User) -> None:
    other = await make_company(session, user, name=f"Bolag {uuid4().hex[:6]}")
    expires = datetime(2099, 1, 1, tzinfo=UTC)
    await open_payments(session, other, user, consent_expires=expires)
    assert await find_reusable_sessions(session, user.id, company) == []
    # The same row at Enable Banking is offered: only the aggregator keeps the other one out.
    await insert_connection(
      session, other, user, status="active", bank_name="SEB", provider="seb-se", session_id="sess-eb", accounts_data=ACCOUNTS, consent_expires=expires
    )
    assert [s["sessionId"] for s in await find_reusable_sessions(session, user.id, company)] == ["sess-eb"]
