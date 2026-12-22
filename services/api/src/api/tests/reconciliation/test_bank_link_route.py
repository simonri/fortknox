"""Port of src/app/api/reconciliation/bank/link/__tests__/route.test.ts (8 cases): POST /reconciliation/bank/link. The
TS mocked manualLink and linkTransactionToVouchers; here they are replaced on the bank module the route calls, and the
wrapper (auth, company, write guard) is real."""

import httpx
import pytest
from api.reconciliation import bank_reconciliation as bank
from api.tests.fixtures.pg import Seeded
from api.tests.reconciliation.conftest import Recorder, anonymous, make_viewer
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/reconciliation/bank/link"
TX_ID = "11111111-1111-4111-8111-111111111111"
JE_ID = "22222222-2222-4222-8222-222222222222"
JE_ID_2 = "33333333-3333-4333-8333-333333333333"


class Mocks:
  def __init__(self) -> None:
    self.manual_link = Recorder({"success": True})
    self.link_to_vouchers = Recorder({"success": True, "allocations": []})


@pytest.fixture
def mocks(monkeypatch: pytest.MonkeyPatch) -> Mocks:
  m = Mocks()
  monkeypatch.setattr(bank, "manual_link", m.manual_link)
  monkeypatch.setattr(bank, "link_transaction_to_vouchers", m.link_to_vouchers)
  return m


class TestBankLinkRoute:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, tenant: Seeded, mocks: Mocks) -> None:
    res = await anonymous(app, "POST", URL, json={"transaction_id": TX_ID, "journal_entry_id": JE_ID})
    assert res.status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await make_viewer(session, tenant)
    res = await client.post(URL, json={"transaction_id": TX_ID, "journal_entry_id": JE_ID})
    assert res.status_code == 403

  async def test_rejects_a_non_uuid_transaction_id_with_400(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    res = await client.post(URL, json={"transaction_id": "not-a-uuid", "journal_entry_id": JE_ID})
    assert res.status_code == 400
    assert mocks.manual_link.calls == []

  async def test_surfaces_a_manual_link_failure_as_400_with_the_service_error(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    mocks.manual_link.result = {"success": False, "error": "Transaktionen är redan kopplad till en verifikation."}
    res = await client.post(URL, json={"transaction_id": TX_ID, "journal_entry_id": JE_ID})
    assert res.status_code == 400
    assert res.json()["error"] == "Transaktionen är redan kopplad till en verifikation."

  async def test_links_the_transaction_defaulting_the_account_to_1930(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    res = await client.post(URL, json={"transaction_id": TX_ID, "journal_entry_id": JE_ID})
    assert res.status_code == 200
    assert res.json()["data"]["success"] is True
    args, kwargs = mocks.manual_link.calls[0]
    assert (args[1], args[2], args[3], args[4], args[5]) == (tenant.company_id, TX_ID, JE_ID, tenant.user_id, "1930")
    # The person picked the verifikat, so the row's underlag goes onto it (crm#1101).
    assert kwargs == {"anchor_underlag": True, "link_basis": "user_confirmed"}

  async def test_splits_the_transaction_over_several_verifikat_when_allocations_are_given(
    self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks
  ) -> None:
    """1:N, #1553: allocations instead of journal_entry_id."""
    mocks.link_to_vouchers.result = {
      "success": True,
      "allocations": [{"journal_entry_id": JE_ID, "amount": -500}, {"journal_entry_id": JE_ID_2, "amount": -300}],
    }
    res = await client.post(
      URL,
      json={
        "transaction_id": TX_ID,
        "account_number": "1940",
        "allocations": [{"journal_entry_id": JE_ID, "amount": -500}, {"journal_entry_id": JE_ID_2, "amount": -300}],
      },
    )
    assert res.status_code == 200
    body = res.json()["data"]
    assert body["success"] is True
    assert len(body["allocations"]) == 2
    args, _ = mocks.link_to_vouchers.calls[0]
    assert (args[1], args[2], args[4], args[5]) == (tenant.company_id, TX_ID, tenant.user_id, "1940")
    assert args[3] == [{"journal_entry_id": JE_ID, "amount": -500}, {"journal_entry_id": JE_ID_2, "amount": -300}]
    assert mocks.manual_link.calls == []

  async def test_rejects_both_neither_or_a_single_allocation(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    allocations = [{"journal_entry_id": JE_ID, "amount": -500}, {"journal_entry_id": JE_ID_2, "amount": -300}]
    both = await client.post(URL, json={"transaction_id": TX_ID, "journal_entry_id": JE_ID, "allocations": allocations})
    assert both.status_code == 400
    neither = await client.post(URL, json={"transaction_id": TX_ID})
    assert neither.status_code == 400
    single = await client.post(URL, json={"transaction_id": TX_ID, "allocations": [{"journal_entry_id": JE_ID, "amount": -800}]})
    assert single.status_code == 400
    assert mocks.manual_link.calls == []
    assert mocks.link_to_vouchers.calls == []

  async def test_surfaces_a_refused_split_as_400_with_the_service_error(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    mocks.link_to_vouchers.result = {"success": False, "error": "Fördelningen (-700) stämmer inte med transaktionens belopp (-800)."}
    res = await client.post(
      URL, json={"transaction_id": TX_ID, "allocations": [{"journal_entry_id": JE_ID, "amount": -400}, {"journal_entry_id": JE_ID_2, "amount": -300}]}
    )
    assert res.status_code == 400
    assert res.json()["error"] == "Fördelningen (-700) stämmer inte med transaktionens belopp (-800)."
