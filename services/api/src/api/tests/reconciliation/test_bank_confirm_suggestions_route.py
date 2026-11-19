"""Port of src/app/api/reconciliation/bank/confirm-suggestions/__tests__/route.test.ts (6 cases). The TS mocked the
suggestions service; here confirm/reject are replaced on api.reconciliation.suggestions."""

import httpx
import pytest
from api.reconciliation import suggestions
from api.reconciliation.suggestions import SuggestionActionResult, SuggestionSkip
from api.tests.fixtures.pg import Seeded
from api.tests.reconciliation.conftest import Recorder, anonymous, make_viewer
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/reconciliation/bank/confirm-suggestions"
TX_1 = "11111111-1111-4111-8111-111111111111"
TX_2 = "22222222-2222-4222-8222-222222222222"


class Mocks:
  def __init__(self) -> None:
    self.confirm = Recorder(SuggestionActionResult(confirmed=[TX_1]))
    self.reject = Recorder(SuggestionActionResult(rejected=[TX_1]))


@pytest.fixture
def mocks(monkeypatch: pytest.MonkeyPatch) -> Mocks:
  m = Mocks()
  monkeypatch.setattr(suggestions, "confirm_journal_entry_suggestions", m.confirm)
  monkeypatch.setattr(suggestions, "reject_journal_entry_suggestions", m.reject)
  return m


class TestConfirmSuggestionsRoute:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, tenant: Seeded, mocks: Mocks) -> None:
    res = await anonymous(app, "POST", URL, json={"transaction_ids": [TX_1], "action": "confirm"})
    assert res.status_code == 401
    assert mocks.confirm.calls == []

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await make_viewer(session, tenant)
    res = await client.post(URL, json={"transaction_ids": [TX_1], "action": "confirm"})
    assert res.status_code == 403
    assert mocks.confirm.calls == []

  async def test_rejects_an_empty_transaction_ids_array_with_400(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    res = await client.post(URL, json={"transaction_ids": [], "action": "confirm"})
    assert res.status_code == 400
    assert mocks.confirm.calls == []

  async def test_rejects_an_unknown_action_with_400(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    res = await client.post(URL, json={"transaction_ids": [TX_1], "action": "maybe"})
    assert res.status_code == 400

  async def test_confirms_and_reports_skipped_pairs_in_snake_case(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    mocks.confirm.result = SuggestionActionResult(confirmed=[TX_1], skipped=[SuggestionSkip(TX_2, "voucher_consumed")])
    res = await client.post(URL, json={"transaction_ids": [TX_1, TX_2], "action": "confirm"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["confirmed"] == [TX_1]
    # `message: undefined` is dropped by JSON.stringify.
    assert data["skipped"] == [{"transaction_id": TX_2, "reason": "voucher_consumed"}]
    args, _ = mocks.confirm.calls[0]
    assert (args[1], args[2], args[3]) == (tenant.company_id, tenant.user_id, [TX_1, TX_2])
    assert mocks.reject.calls == []

  async def test_routes_action_reject_to_the_reject_service(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    res = await client.post(URL, json={"transaction_ids": [TX_1], "action": "reject"})
    assert res.status_code == 200
    assert res.json()["data"]["rejected"] == [TX_1]
    args, _ = mocks.reject.calls[0]
    assert (args[1], args[2], args[3]) == (tenant.company_id, tenant.user_id, [TX_1])
    assert mocks.confirm.calls == []
