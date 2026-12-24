"""Port of src/extensions/general/enable-banking/__tests__/open-payments-branch.test.ts (5 cases): sync_account_transactions
branches on the aggregator the ingest route names. An Open Payments row is read through
api.transactions.bank_feed_sync, and its typed Connect failures come back as the classes every Enable Banking caller already
dispatches on; an Enable Banking row (no aggregator on the route, or 'enable_banking') takes the path it always took.

As in the TS, the two readers, the party builder, the route and the document archive are replaced. The connection row the
branch reads (affiliated_aspsp_id, psu_type) is a real one.
"""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping import document_service
from api.mcp import service as connect
from api.models.user import User
from api.open_banking import api_client
from api.open_banking.api_client import AspspUnavailableError, ConnectorSyncError, SessionExpiredError
from api.open_banking.sync import sync_account_transactions, to_enable_banking_sync_error
from api.tests.banking.test_enable_banking_connect_route import insert_connection
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.transactions import bank_feed_party, bank_feed_sync, ingest_route
from api.transactions.bank_feed_errors import ConsentOverError, ProviderUnavailableError, RateLimitedError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PARTY = {"orgNumber": "5595386219", "accountContext": "corporate", "bic": "SWEDSESS", "affiliatedAspspId": "08999"}
READ = {
  "imported": 2,
  "duplicates": 1,
  "errors": 0,
  "transactionIds": ["t1", "t2"],
  "returnedMinBookingDate": "2026-10-01",
  "returnedMaxBookingDate": "2026-10-10",
  "requestedFromDate": "2026-09-01",
  "effectiveFromDate": None,
  "historyNarrowed": False,
  "truncated": False,
}


async def ingest(*_: Any) -> dict[str, Any]:
  return {"imported": 0, "duplicates": 0, "errors": 0, "transaction_ids": []}


class Mocks:
  def __init__(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: str, connection: str) -> None:
    self.session = session
    self.company = company
    self.connection = connection
    self.route: dict[str, Any] = {
      "connectionId": connection,
      "sessionId": "consent-1",
      "accountUid": "ACC003",
      "cashAccountId": "cash-1",
      "ledgerAccount": "1930",
      "currency": "SEK",
      "token": "t",
      "aggregator": "open_payments",
      "bic": "SWEDSESS",
    }
    self.fetches: list[Any] = []
    self.balances: list[Any] = []
    self.uploads: list[Any] = []
    self.parties: list[dict[str, Any]] = []
    self.reads: list[dict[str, Any]] = []
    self.read_error: Exception | None = None

    async def route(*_: Any, **__: Any) -> dict[str, Any]:
      return self.route

    async def fetch(*args: Any) -> dict[str, Any]:
      self.fetches.append(args)
      return {"transactions": [], "rawPages": []}

    async def balance(*args: Any) -> None:
      self.balances.append(args)

    async def upload(*args: Any) -> dict[str, Any]:
      self.uploads.append(args)
      return {"id": "doc"}

    async def party(_session: AsyncSession, input_: dict[str, Any]) -> dict[str, Any]:
      self.parties.append(input_)
      return {"ok": True, "party": PARTY}

    async def read(_session: AsyncSession, input_: dict[str, Any]) -> dict[str, Any]:
      self.reads.append(input_)
      if self.read_error is not None:
        raise self.read_error
      return dict(READ)

    monkeypatch.setattr(ingest_route, "resolve_bank_ingest_route", route)
    monkeypatch.setattr(api_client, "get_all_transactions_with_raw", fetch)
    monkeypatch.setattr(api_client, "get_account_balance", balance)
    monkeypatch.setattr(document_service, "upload_document", upload)
    monkeypatch.setattr(bank_feed_party, "build_bank_feed_party", party)
    monkeypatch.setattr(bank_feed_sync, "sync_open_payments_account", read)
    fake_if_stubbed(monkeypatch, connect, "bank_connector_mode", lambda company_id=None: None)

  async def sync(self, options: dict[str, Any] | None = None, **account: Any) -> dict[str, Any]:
    stored = {"uid": "ACC003", "currency": "SEK", "iban": "SE8050000000052131234567", "enabled": True, "ledger_account": "1930", **account}
    return await sync_account_transactions(self.session, self.company, "user-1", self.connection, stored, "2026-09-01", "2026-10-12", ingest, options)


@pytest_asyncio.fixture
async def m(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> Mocks:
  connection = await insert_connection(
    session,
    company,
    user,
    status="active",
    bank_name="Swedbank",
    aggregator="open_payments",
    bic="SWEDSESS",
    provider="open_payments",
    session_id="consent-1",
    affiliated_aspsp_id="08999",
    psu_type="business",
  )
  return Mocks(monkeypatch, session, str(company), connection)


class TestSyncAccountTransactionsOnAnOpenPaymentsRoute:
  async def test_delegates_to_the_core_open_payments_sync_with_the_rows_party_and_never_calls_enable_banking(self, m: Mocks) -> None:
    signer = {"personalNumber": None, "ipAddress": "203.0.113.1", "userAgent": "UA"}
    result = await m.sync({"skipAutoCategorization": True, "signer": signer})
    assert result == {
      "imported": 2,
      "duplicates": 1,
      "errors": 0,
      "transactionIds": ["t1", "t2"],
      "returnedMinBookingDate": "2026-10-01",
      "returnedMaxBookingDate": "2026-10-10",
      "requestedFromDate": "2026-09-01",
      "historyNarrowed": False,
    }
    [party] = m.parties
    assert (party["bic"], party["affiliatedAspspId"], party["psuType"], party["signer"]) == ("SWEDSESS", "08999", "business", signer)
    [read] = m.reads
    assert (read["companyId"], read["connectionId"], read["fromDate"], read["toDate"]) == (m.company, m.connection, "2026-09-01", "2026-10-12")
    assert read["ingest"] is ingest
    assert read["party"] == PARTY
    assert read["options"] == {"skipAutoCategorization": True}
    assert (m.fetches, m.balances, m.uploads) == ([], [], [])

  async def test_hands_the_connections_bank_to_the_core_sync(self, m: Mocks) -> None:
    # The core sync reads Nordea's card holds by it (crm#2076).
    await m.sync({"bankName": "Nordea"})
    await m.sync()
    assert m.reads[0]["bankName"] == "Nordea"
    assert "bankName" not in m.reads[1]

  async def test_still_refuses_a_changed_ledger_before_anything_is_fetched(self, m: Mocks) -> None:
    with pytest.raises(Exception) as caught:
      await m.sync(ledger_account="1931")
    assert getattr(caught.value, "code", None) == "PT409"
    assert m.reads == []

  async def test_translates_the_connect_failures_into_the_enable_banking_classes_its_callers_handle(self, m: Mocks) -> None:
    assert isinstance(to_enable_banking_sync_error(ConsentOverError("over", status=410), "2026-09-01"), SessionExpiredError)
    limited = to_enable_banking_sync_error(RateLimitedError("budget", status=429, retry_after_seconds=3600), "2026-09-01")
    assert isinstance(limited, AspspUnavailableError)
    assert (limited.reason, limited.date_from, limited.rate_limit) == ("rate-limited", "2026-09-01", {"dailyQuota": True, "retryAfterSeconds": 3600})
    down = to_enable_banking_sync_error(ProviderUnavailableError("down", code="CONNECTOR_AIS_PROVIDER_FAILED", status=502), "2026-09-01")
    assert isinstance(down, ConnectorSyncError)
    assert (down.status, down.code) == (502, "CONNECTOR_AIS_PROVIDER_FAILED")
    other = Exception("plain")
    assert to_enable_banking_sync_error(other, "2026-09-01") is other
    m.read_error = ConsentOverError("over")
    with pytest.raises(SessionExpiredError):
      await m.sync()

  @pytest.mark.parametrize("aggregator", [None, "enable_banking"])
  async def test_takes_the_enable_banking_path_when_the_route_names_no_aggregator_or_enable_banking(self, m: Mocks, aggregator: str | None) -> None:
    del m.route["bic"], m.route["aggregator"]
    if aggregator:
      m.route["aggregator"] = aggregator
    await m.sync()
    assert len(m.fetches) == 1
    assert m.reads == []
