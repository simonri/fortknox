"""Port of src/extensions/general/enable-banking/__tests__/sync-connector-mode.test.ts (10 cases): syncAccountTransactions
through the hosted connector (POST {connector}/sync).

The TS stubbed the global fetch, mocked bankConnectorMode, uploadDocument and the api-client's transaction and balance
reads, and answered the route RPC from a supabase stand-in. Here fetch is api.common.fetch's (looked up at call
time), bankConnectorMode is replaced on mcp's module, the route RPC is resolve_bank_ingest_route_rpc (the real
resolveBankIngestRoute checks it), and the connect-contract schemas, mcp's stubs, run with their zod behavior
(eb_fakes.fake_connect_contract) until mcp lands. The stalled-body case uses a short budget instead of fake timers and
asserts the abort's outcome as well as the abort itself."""

import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from api.bookkeeping import document_service
from api.common import fetch as fetch_module
from api.mcp import service as connect
from api.open_banking import api_client, sync
from api.open_banking.api_client import AspspUnavailableError, ConnectorSyncError, SessionExpiredError
from api.open_banking.sync import sync_account_transactions
from api.tests.banking.eb_fakes import fake_connect_codes, fake_connect_contract
from api.transactions import ingest_route
from api.transactions.external_id import build_stable_external_ids
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

REMOTE = {
  "transactions": [
    {
      "booking_date": "2026-09-01",
      "amount": -125.5,
      "currency": "SEK",
      "description": "Kortköp ICA",
      "counterparty_name": "ICA Maxi",
      "counterparty_account": "SE45 5000 0000 0583 9825 7466",
      "reference": None,
      "merchant_category_code": "5411",
      "bank_transaction_code": "PMNT/CCRD",
      "proprietary_bank_transaction_code": None,
    },
    {
      "booking_date": "2026-09-01",
      "amount": -125.5,
      "currency": "SEK",
      "description": "Kortköp ICA",
      "counterparty_name": "ICA Maxi",
      "counterparty_account": "123456789",
      "reference": None,
      "merchant_category_code": None,
      "bank_transaction_code": None,
      "proprietary_bank_transaction_code": None,
    },
  ],
  "raw_pages": ['{"page":1}', '{"page":2}'],
  "skipped_pending": 1,
  "returned_min_booking_date": "2026-09-01",
  "returned_max_booking_date": "2026-09-01",
  "effective_date_from": None,
  "pages": 2,
}


def account() -> dict[str, Any]:
  return {
    "uid": "acc-1",
    "iban": "SE45 5000 0000 0583 9825 7466",
    "name": "Företagskonto",
    "currency": "SEK",
    "enabled": True,
    "balance_updated_at": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
  }


def response(status: int, body: Any, headers: dict[str, str] | None = None) -> httpx.Response:
  return httpx.Response(status, content=json.dumps(body).encode(), headers={"content-type": "application/json", **(headers or {})})


class Connector:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.calls: list[tuple[str, dict[str, Any]]] = []
    self.answer: Any = None
    self.uploads: list[tuple[Any, ...]] = []
    self.upload_ids: list[str] = []

    async def fetch(url: str, init: dict[str, Any] | None = None) -> Any:
      self.calls.append((url, dict(init or {})))
      answer = self.answer
      if isinstance(answer, BaseException):
        raise answer
      return answer

    async def rpc(*_: Any, **__: Any) -> dict[str, Any]:
      return {
        "connectionId": "conn-1",
        "sessionId": "sess-1",
        "accountUid": "acc-1",
        "currency": "SEK",
        "cashAccountId": "cash-1",
        "ledgerAccount": "1930",
        "token": "route-token",
      }

    async def upload(*args: Any) -> Any:
      self.uploads.append(args)
      return {"id": self.upload_ids.pop(0) if self.upload_ids else "doc"}

    async def no_direct_fetch(*_: Any) -> Any:
      raise AssertionError("the direct path must not run in connector mode")

    async def no_balance(*_: Any) -> Any:
      return None

    monkeypatch.setattr(fetch_module, "fetch", fetch)
    monkeypatch.setattr(
      connect, "bank_connector_mode", lambda company_id=None: {"baseUrl": "https://connect.accounted.se/api/connect/bank", "key": "gnubok_ck_test"}
    )
    monkeypatch.setattr(ingest_route, "resolve_bank_ingest_route_rpc", rpc)
    monkeypatch.setattr(document_service, "upload_document", upload)
    monkeypatch.setattr(api_client, "get_all_transactions_with_raw", no_direct_fetch)
    monkeypatch.setattr(api_client, "get_account_balance", no_balance)
    fake_connect_contract(monkeypatch)
    fake_connect_codes(monkeypatch)


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Connector:
  return Connector(monkeypatch)


class Ingest:
  def __init__(self) -> None:
    self.calls: list[tuple[Any, ...]] = []

  async def __call__(self, *args: Any) -> dict[str, Any]:
    self.calls.append(args)
    return {"imported": 2, "duplicates": 0, "errors": 0, "reconciled": 0, "auto_categorized": 0, "auto_matched_invoices": 0, "transaction_ids": []}


async def run(session: AsyncSession, acc: dict[str, Any], ingest: Any = None, options: Any = None) -> dict[str, Any]:
  return await sync_account_transactions(session, "company-1", "user-1", "conn-1", acc, "2026-08-01", "2026-09-03", ingest or Ingest(), options)


class TestSyncAccountTransactionsInConnectorMode:
  async def test_calls_the_connector_sync_operation_and_ingests_with_the_same_stored_keys(self, session: AsyncSession, c: Connector) -> None:
    c.answer = response(200, REMOTE)
    ingest = Ingest()
    acc = account()
    result = await run(session, acc, ingest, {"strategy": "longest"})

    url, init = c.calls[0]
    assert url == "https://connect.accounted.se/api/connect/bank/sync"
    assert init["headers"] == {
      "Authorization": "Bearer gnubok_ck_test",
      "X-Connect-Contract-Version": "2026-10-17",
      "Content-Type": "application/json",
      "Accept": "application/json",
      "X-Connector-Company": "company-1",
    }
    assert init["redirect"] == "error"
    assert json.loads(init["body"]) == {
      "session_id": "sess-1",
      "account_uid": "acc-1",
      "account_currency": "SEK",
      "date_from": "2026-08-01",
      "date_to": "2026-09-03",
      "strategy": "longest",
    }

    raw = ingest.calls[0][3]
    expected_ids = build_stable_external_ids("eb", "SE4550000000058398257466", [{"date": "2026-09-01", "amount": Decimal("-125.5")}] * 2)
    assert [r["external_id"] for r in raw] == expected_ids
    assert raw[0]["date"] == "2026-09-01"
    assert raw[0]["amount"] == Decimal("-125.5")
    assert isinstance(raw[0]["amount"], Decimal)
    assert raw[0]["counterparty_iban"] == "SE4550000000058398257466"
    assert raw[0]["counterparty_account"] is None
    assert raw[0]["import_source"] == "enable_banking"
    assert raw[0]["bank_connection_id"] == "conn-1"
    assert raw[1]["counterparty_iban"] is None
    assert raw[1]["counterparty_account"] == "123456789"
    # A service that predates the optional fields: the rows sync without them.
    assert [raw[0][key] for key in ("reference", "value_date", "provider_transaction_id", "raw_document_id")] == [None] * 4
    assert acc["dedup_scope"] == "SE4550000000058398257466"
    assert len(c.uploads) == 2
    assert result["imported"] == 2
    assert result["returnedMinBookingDate"] == "2026-09-01"
    assert result["returnedMaxBookingDate"] == "2026-09-01"

  async def test_reads_connector_amounts_as_decimal_money_with_the_direct_paths_stored_keys(self, session: AsyncSession, c: Connector) -> None:
    # Not a TS case (Fortknox's money rule): the connector's JSON numbers reach the ingest as Decimal, with the digits
    # and the external ids the direct path's convert_transaction gives the same bank amounts.
    amounts = [(-125.5, "125.50", "DBIT"), (100, "100", "CRDT"), (0.1, "0.10", "CRDT")]
    remote = {
      **REMOTE,
      "transactions": [{**REMOTE["transactions"][1], "amount": amount} for amount, _, _ in amounts],
      "skipped_pending": 0,
    }
    c.answer = response(200, remote)
    ingest = Ingest()
    await run(session, account(), ingest)
    raw = ingest.calls[0][3]
    direct = [
      api_client.convert_transaction(
        {"transaction_amount": {"amount": text, "currency": "SEK"}, "credit_debit_indicator": indicator, "booking_date": "2026-09-01"}, "SEK"
      )["amount"]
      for _, text, indicator in amounts
    ]
    assert [r["amount"] for r in raw] == [Decimal("-125.5"), Decimal(100), Decimal("0.1")]
    assert all(isinstance(r["amount"], Decimal) for r in raw)
    assert [r["amount"] for r in raw] == direct
    assert [str(r["amount"]) for r in raw] == [str(d) for d in direct]
    direct_ids = build_stable_external_ids("eb", "SE4550000000058398257466", [{"date": "2026-09-01", "amount": d} for d in direct])
    assert [r["external_id"] for r in raw] == direct_ids

  async def test_keeps_nordeas_card_holds_out_on_the_connector_path_too(self, session: AsyncSession, c: Connector) -> None:
    # crm#2076.
    hold = {
      **REMOTE["transactions"][0],
      "booking_date": "2026-11-21",
      "value_date": "2026-11-21",
      "description": "Reservation Kortköp FACEBK *7K4XZ2PQ9M",
    }
    c.answer = response(200, {**REMOTE, "transactions": [*REMOTE["transactions"], hold]})
    ingest = Ingest()
    result = await run(session, account(), ingest, {"bankName": "Nordea"})
    assert [r["description"] for r in ingest.calls[0][3]] == ["Kortköp ICA", "Kortköp ICA"]
    # The service's pending entry and the hold: both not booked.
    assert (result["notBooked"], result["returnedMaxBookingDate"]) == (2, "2026-09-01")

  async def test_carries_every_contract_field_to_ingest_and_links_each_row_to_the_raw_page_it_came_in(self, session: AsyncSession, c: Connector) -> None:
    row = {
      "booking_date": "2026-09-02",
      "amount": 1250,
      "currency": "SEK",
      "description": "Faktura 1001",
      "counterparty_name": "Kund AB",
      "counterparty_account": "SE4550000000058398257466",
      "reference": "1001000000017",
      "merchant_category_code": "5411",
      "bank_transaction_code": "PMNT/RCDT",
      "proprietary_bank_transaction_code": "BG",
      "value_date": "2026-09-03",
      "provider_transaction_id": "ENTRY-1",
      "end_to_end_id": "ACC0F3A2026",
      "counterparty_iban": "SE4550000000058398257466",
      "raw_page_index": 1,
      "counterparty_org_number": "5560160680",
      "instructed_amount": 112.5,
      "instructed_currency": "EUR",
      "exchange_rate": 11.11,
      "balance_after": 20500.5,
      "is_enriched": True,
      "parts": [
        {
          "amount": 1250,
          "currency": "SEK",
          "counterparty_name": "Kund AB",
          "counterparty_org_number": "5560160680",
          "counterparty_account": None,
          "reference": "1001000000017",
          "invoice_numbers": ["1001"],
          "message": None,
          "provider_part_id": "P1",
        }
      ],
    }
    # Every contract field and the ingest field it must reach. The Bankgirot split (`parts`) lands nowhere yet.
    lands: dict[str, dict[str, Any]] = {
      "booking_date": {"date": "2026-09-02"},
      "amount": {"amount": Decimal(1250)},
      "currency": {"currency": "SEK"},
      "description": {"description": "Faktura 1001"},
      "counterparty_name": {"merchant_name": "Kund AB"},
      "counterparty_account": {"counterparty_iban": "SE4550000000058398257466"},
      "reference": {"reference": "1001000000017"},
      "merchant_category_code": {"mcc_code": 5411},
      "bank_transaction_code": {"bank_transaction_code": "PMNT/RCDT"},
      "proprietary_bank_transaction_code": {"proprietary_bank_transaction_code": "BG"},
      "value_date": {"value_date": "2026-09-03"},
      "provider_transaction_id": {"provider_transaction_id": "ENTRY-1"},
      "end_to_end_id": {"end_to_end_id": "ACC0F3A2026"},
      "counterparty_iban": {"counterparty_iban": "SE4550000000058398257466"},
      "raw_page_index": {"raw_document_id": "doc-p2"},
      "counterparty_org_number": {"counterparty_org_number": "5560160680"},
      "instructed_amount": {"instructed_amount": Decimal("112.5")},
      "instructed_currency": {"instructed_currency": "EUR"},
      # A SEK account: the bank's rate rides exchange_rate.
      "exchange_rate": {"exchange_rate": Decimal("11.11")},
      "balance_after": {"balance_after": Decimal("20500.5")},
      "is_enriched": {"is_enriched": True},
      "parts": {},
    }
    assert set(lands) == set(row)
    c.upload_ids = ["doc-p1", "doc-p2"]
    c.answer = response(200, {**REMOTE, "transactions": [row, {**row, "booking_date": "2026-09-04", "raw_page_index": 2}]})
    ingest = Ingest()
    await run(session, account(), ingest)
    raw = ingest.calls[0][3]
    for field, expected in lands.items():
      assert {key: raw[0][key] for key in expected} == expected, field
    assert isinstance(raw[0]["balance_after"], Decimal)
    # An index past the archived pages links nothing rather than a wrong page.
    assert raw[1]["raw_document_id"] is None

  async def test_maps_the_connector_410_onto_session_expired_error(self, session: AsyncSession, c: Connector) -> None:
    c.answer = response(410, {"error": "expired", "code": "CONNECTOR_BANK_SESSION_EXPIRED", "retryable": False})
    with pytest.raises(SessionExpiredError):
      await run(session, account())

  async def test_preserves_the_banks_rate_limit_through_the_connector(self, session: AsyncSession, c: Connector) -> None:
    c.answer = response(
      429,
      {"error": "The bank is rate limiting this consent", "code": "CONNECTOR_BANK_RATE_LIMITED", "retryable": True, "detail": "ASPSP_RATE_LIMIT_EXCEEDED"},
      {"Retry-After": "900"},
    )
    with pytest.raises(AspspUnavailableError) as caught:
      await run(session, account())
    assert caught.value.status == 429
    assert caught.value.reason == "rate-limited"
    assert caught.value.rate_limit == {"dailyQuota": True, "retryAfterSeconds": 900}

  async def test_surfaces_other_connector_failures_as_connector_sync_error_never_as_a_dead_session(self, session: AsyncSession, c: Connector) -> None:
    c.answer = response(429, {"error": "busy", "code": "CONNECTOR_RATE_LIMITED"})
    with pytest.raises(ConnectorSyncError, match="CONNECTOR_RATE_LIMITED") as caught:
      await run(session, account())
    assert caught.value.status == 429
    assert caught.value.code == "CONNECTOR_RATE_LIMITED"
    assert not isinstance(caught.value, SessionExpiredError)

  async def test_refuses_an_unexpected_response_shape_and_names_the_failing_fields(self, session: AsyncSession, c: Connector) -> None:
    c.answer = response(
      200,
      {
        "transactions": [{"booking_date": "2026-09-03", "amount": "12.50", "currency": "SEK", "description": "x"}],
        "raw_pages": [],
        "skipped_pending": 0,
        "returned_min_booking_date": None,
        "returned_max_booking_date": None,
        "effective_date_from": None,
        "pages": 1,
      },
    )
    with capture_logs() as logs, pytest.raises(ConnectorSyncError, match="unexpected shape") as caught:
      await run(session, account())
    err = caught.value
    assert err.code == "CONNECTOR_BAD_SHAPE"
    assert any(i.startswith("transactions.0.amount") for i in err.issues or [])
    assert any(i.startswith("transactions.0.counterparty_name") for i in err.issues or [])
    warned = [e for e in logs if e["event"] == "[enable-banking] Connector sync response failed the wire contract"]
    assert warned and warned[0]["log_level"] == "warning"
    assert warned[0]["connectionId"] == "conn-1"
    assert warned[0]["accountUid"] == "acc-1"
    assert warned[0]["issues"] == err.issues

  async def test_wraps_the_timeout_abort_as_connector_timeout(self, session: AsyncSession, c: Connector) -> None:
    abort = Exception("This operation was aborted")
    abort.name = "AbortError"  # type: ignore[attr-defined]
    c.answer = abort
    with pytest.raises(ConnectorSyncError) as caught:
      await run(session, account())
    assert caught.value.status is None
    assert caught.value.code == "CONNECTOR_TIMEOUT"

  async def test_wraps_a_transport_failure_as_connector_sync_error(self, session: AsyncSession, c: Connector) -> None:
    c.answer = TypeError("fetch failed")
    with pytest.raises(ConnectorSyncError) as caught:
      await run(session, account())
    assert caught.value.status is None
    assert caught.value.code == "CONNECTOR_TRANSPORT"


class TestConnectorTimeoutCoversTheBodyRead:
  async def test_aborts_a_response_whose_body_stalls_instead_of_hanging_past_the_budget(
    self, session: AsyncSession, c: Connector, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    class Stalled:
      status_code = 200
      headers: dict[str, str] = {}

      async def aread(self) -> bytes:
        await asyncio.Event().wait()  # never settles: only the abort signal can end it
        return b""

    c.answer = Stalled()
    monkeypatch.setattr(sync, "CONNECTOR_SYNC_TIMEOUT_MS", 50)
    with pytest.raises(ConnectorSyncError) as caught:
      await asyncio.wait_for(run(session, account()), timeout=5)
    assert len(c.calls) == 1
    assert c.calls[0][1]["signal"].aborted is True
    assert caught.value.code == "CONNECTOR_TIMEOUT"
