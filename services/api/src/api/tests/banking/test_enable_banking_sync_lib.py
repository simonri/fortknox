"""Port of src/extensions/general/enable-banking/lib/__tests__/sync.test.ts (30 cases): syncAccountTransactions on the
direct Enable Banking path.

The TS mocked api-client (getAllTransactionsWithRaw, convertTransaction, getAccountBalance), uploadDocument and
resolveBankIngestRoute, and injected the ingest function. Here the same seams are replaced on their modules
(api_client, document_service, ingest_route) and `ingest` is a recorder; bankConnectorMode (mcp's stub) answers None,
the direct path. Each archive upload runs in a savepoint, so the session is the real test session. console.error/warn
spies are structlog's capture_logs.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from api.bookkeeping import document_service
from api.mcp import service as connect
from api.open_banking import api_client, ingest_route
from api.open_banking.sync import sync_account_transactions
from api.tests.ledger.owner_fakes import fake_if_stubbed
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

USER_ID = "user-1"
COMPANY_ID = "company-1"
CONNECTION_ID = "conn-1"


def make_account(**overrides: Any) -> dict[str, Any]:
  return {"uid": "acc-uid-1", "currency": "SEK", **overrides}


def iso(delta: timedelta) -> str:
  return (datetime.now(UTC) + delta).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def page(**fields: Any) -> dict[str, Any]:
  return {"transaction_amount": {"amount": fields.pop("amount"), "currency": fields.pop("currency", "SEK")}, **fields}


class Mocks:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.route_calls: list[tuple[Any, ...]] = []
    self.route_impl: Any = self._default_route
    self.fetch_calls: list[tuple[Any, ...]] = []
    self.fetch_results: list[Any] = []
    self.fetch_default: Any = None
    self.convert_impl: Any = lambda tx, currency: (_ for _ in ()).throw(AssertionError("convertTransaction not set"))
    self.balance_calls: list[str] = []
    self.balance_impl: Any = self._reject_balance
    self.uploads: list[tuple[Any, ...]] = []
    self.upload_error: Exception | None = None
    self.ingest_calls: list[tuple[Any, ...]] = []
    self.ingest_result: dict[str, Any] = {
      "imported": 1,
      "duplicates": 0,
      "errors": 0,
      "reconciled": 0,
      "auto_categorized": 0,
      "auto_matched_invoices": 0,
      "transaction_ids": ["tx-1"],
    }

    async def resolve(session: Any, company_id: str, connection_id: str, account_uid: str, currency: str) -> Any:
      self.route_calls.append((company_id, connection_id, account_uid, currency))
      return await self.route_impl(connection_id, account_uid, currency)

    async def get_all_transactions_with_raw(*args: Any) -> Any:
      self.fetch_calls.append(args)
      return self.fetch_results.pop(0) if self.fetch_results else self.fetch_default

    def convert_transaction(tx: Any, currency: str) -> Any:
      return self.convert_impl(tx, currency)

    async def get_account_balance(uid: str, _psu: Any = None, _account_currency: str | None = None) -> Any:
      self.balance_calls.append(uid)
      return await self.balance_impl()

    async def upload_document(*args: Any) -> Any:
      self.uploads.append(args)
      if self.upload_error is not None:
        raise self.upload_error
      return {"id": "doc-1"}

    monkeypatch.setattr(ingest_route, "resolve_bank_ingest_route", resolve)
    monkeypatch.setattr(api_client, "get_all_transactions_with_raw", get_all_transactions_with_raw)
    monkeypatch.setattr(api_client, "convert_transaction", convert_transaction)
    monkeypatch.setattr(api_client, "get_account_balance", get_account_balance)
    monkeypatch.setattr(document_service, "upload_document", upload_document)
    fake_if_stubbed(monkeypatch, connect, "bank_connector_mode", lambda company_id=None: None)

  async def _default_route(self, connection_id: str, account_uid: str, currency: str) -> dict[str, Any]:
    return {
      "connectionId": connection_id,
      "accountUid": account_uid,
      "currency": currency,
      "sessionId": "session",
      "cashAccountId": "cash",
      "ledgerAccount": "1930",
      "token": "route-token",
    }

  async def _reject_balance(self) -> Any:
    raise RuntimeError("skip")

  async def ingest(self, *args: Any) -> dict[str, Any]:
    self.ingest_calls.append(args)
    return self.ingest_result

  def batch(self, call: int = 0) -> list[dict[str, Any]]:
    return self.ingest_calls[call][3]

  def ids(self, call: int = 0) -> list[str]:
    return [t["external_id"] for t in self.batch(call)]


@pytest.fixture
def m(monkeypatch: pytest.MonkeyPatch) -> Mocks:
  return Mocks(monkeypatch)


async def run(session: AsyncSession, m: Mocks, account: dict[str, Any], from_date: str, to_date: str, options: Any = None) -> dict[str, Any]:
  return await sync_account_transactions(session, COMPANY_ID, USER_ID, CONNECTION_ID, account, from_date, to_date, m.ingest, options)


def converted(**fields: Any) -> dict[str, Any]:
  return {"id": "tx-1", "date": "2024-06-15", "booking_date": "2024-06-15", "amount": 100, "currency": "SEK", "description": "Test", **fields}


def by_amount(sign: int = 1, description: str = "Test") -> Any:
  """mockConvertTransaction.mockImplementation: the amount parseFloat reads, dated by booking_date (or value_date)."""

  def convert(tx: dict[str, Any], _currency: str) -> dict[str, Any]:
    day = tx.get("booking_date") or tx.get("value_date")
    return {
      "id": "x",
      "date": day,
      "booking_date": day,
      "amount": sign * float(tx["transaction_amount"]["amount"]),
      "currency": "SEK",
      "description": description,
    }

  return convert


class TestSyncAccountTransactions:
  async def test_does_not_fetch_or_ingest_when_the_authoritative_route_cannot_be_read(self, session: AsyncSession, m: Mocks) -> None:
    async def unavailable(*_: Any) -> Any:
      raise RuntimeError("route unavailable")

    m.route_impl = unavailable
    with pytest.raises(RuntimeError, match="route unavailable"):
      await run(session, m, make_account(), "2024-01-01", "2024-12-31")
    assert m.fetch_calls == []
    assert m.ingest_calls == []

  async def test_rejects_a_changed_destination_before_provider_or_persistence_calls(self, session: AsyncSession, m: Mocks) -> None:
    with pytest.raises(Exception) as caught:
      await run(session, m, make_account(ledger_account="1931"), "2024-01-01", "2024-12-31")
    assert getattr(caught.value, "code", None) == "PT409"
    assert m.fetch_calls == []
    assert m.uploads == []
    assert m.ingest_calls == []

  async def test_rejects_a_partially_persisted_batch_after_archiving_it(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [], "rawPages": ['{"transactions":[]}']}
    m.ingest_result = {"imported": 1, "duplicates": 0, "errors": 1, "first_error": {"code": "PT409", "message": "route changed"}}
    with pytest.raises(Exception) as caught:
      await run(session, m, make_account(), "2024-01-01", "2024-12-31")
    assert getattr(caught.value, "code", None) == "PT409"
    assert "route changed" in str(caught.value)
    assert len(m.uploads) == 1
    assert m.balance_calls == []

  async def test_calls_upload_document_for_each_raw_page_with_correct_filename_pattern(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {
      "transactions": [page(amount="100"), page(amount="200")],
      "rawPages": ['{"transactions":[{"transaction_amount":{"amount":"100"}}]}', '{"transactions":[{"transaction_amount":{"amount":"200"}}]}'],
    }
    m.convert_impl = lambda tx, _c: converted(id=f"tx-{tx['transaction_amount']['amount']}", amount=float(tx["transaction_amount"]["amount"]))
    await run(session, m, make_account(), "2024-01-01", "2024-12-31")
    assert len(m.uploads) == 2
    first = m.uploads[0]
    assert first[3]["name"].startswith("psd2-response_conn-1_acc-uid-1_")
    assert first[3]["name"].endswith("_p1.json")
    assert ":" not in first[3]["name"] and first[3]["name"].count(".") == 1
    assert first[3]["type"] == "application/json"
    assert first[4] == {"upload_source": "api"}
    assert m.uploads[1][3]["name"].endswith("_p2.json")

  async def test_completes_sync_even_if_upload_document_throws(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [page(amount="100")], "rawPages": ['{"transactions":[]}']}
    m.convert_impl = lambda tx, _c: converted()
    m.upload_error = RuntimeError("Storage error")
    with capture_logs() as logs:
      result = await run(session, m, make_account(), "2024-01-01", "2024-12-31")
    assert result["imported"] == 1
    assert result["errors"] == 0
    errors = [entry for entry in logs if entry["log_level"] == "error"]
    assert any(entry["event"] == "raw bank response page not archived" and isinstance(entry.get("error"), Exception) for entry in errors)

  async def test_forwards_strategy_from_sync_options(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [], "rawPages": ["{}"]}
    await run(session, m, make_account(), "2024-01-01", "2024-12-31", {"strategy": "longest"})
    assert m.fetch_calls == [("acc-uid-1", "2024-01-01", "2024-12-31", "longest", {"acceptedHistoryDays": None})]

  async def test_omits_strategy_when_sync_options_do_not_include_it(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [], "rawPages": ["{}"]}
    await run(session, m, make_account(), "2024-01-01", "2024-12-31")
    assert m.fetch_calls == [("acc-uid-1", "2024-01-01", "2024-12-31", None, {"acceptedHistoryDays": None})]

  async def test_passes_raw_transactions_to_ingest_function(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [page(amount="500", booking_date="2024-06-15")], "rawPages": ["{}"]}
    m.convert_impl = lambda tx, _c: converted(id="tx-500", amount=-500, description="Purchase", counterparty_name="Store", merchant_category_code="5411")
    await run(session, m, make_account(), "2024-01-01", "2024-12-31")
    assert len(m.ingest_calls) == 1
    raw = m.batch()
    assert len(raw) == 1
    # Content-derived external_id: eb_{accountScope}_{date}_{öre}_{occurrence}, never the bank's unstable tx id.
    assert raw[0]["external_id"] == "eb_acc-uid-1_2024-06-15_-50000_0"
    assert raw[0]["import_source"] == "enable_banking"
    assert raw[0]["mcc_code"] == 5411
    assert raw[0]["merchant_name"] == "Store"

  async def test_reads_a_numeric_merchant_category_code_as_parse_int_does(self, session: AsyncSession, m: Mocks) -> None:
    # Not in the TS suite: parseInt(5411, 10) reads String(5411); some banks send the MCC as a JSON number.
    m.fetch_default = {"transactions": [page(amount="10", booking_date="2024-06-15")], "rawPages": ["{}"]}
    m.convert_impl = lambda tx, _c: converted(merchant_category_code=5411)
    await run(session, m, make_account(), "2024-01-01", "2024-12-31")
    assert m.batch()[0]["mcc_code"] == 5411

  async def test_skips_pending_entries_and_ingests_only_booked_ones(self, session: AsyncSession, m: Mocks) -> None:
    m.convert_impl = by_amount(-1, "T")
    m.fetch_default = {
      "transactions": [page(amount="50", value_date="2026-02-15"), page(amount="75", booking_date="2026-03-01")],
      "rawPages": ["{}"],
    }
    await run(session, m, make_account(), "2026-01-01", "2026-06-01")
    batch = m.batch()
    assert len(batch) == 1
    assert batch[0]["date"] == "2026-03-01"
    assert batch[0]["external_id"] == "eb_acc-uid-1_2026-03-01_-7500_0"

  async def test_does_not_re_import_a_booked_transaction_when_a_later_sync_returns_it_pending(self, session: AsyncSession, m: Mocks) -> None:
    m.convert_impl = by_amount(-1, "AVI ÖVERDRAG")
    m.fetch_results = [
      {"transactions": [page(amount="100", booking_date="2026-04-21", value_date="2026-02-15")], "rawPages": ["{}"]},
      {"transactions": [page(amount="100", value_date="2026-02-15")], "rawPages": ["{}"]},
    ]
    await run(session, m, make_account(), "2026-01-01", "2026-06-01")
    first = m.batch(0)
    assert len(first) == 1
    assert first[0]["date"] == "2026-04-21"
    assert first[0]["external_id"] == "eb_acc-uid-1_2026-04-21_-10000_0"
    await run(session, m, make_account(), "2026-01-01", "2026-06-01")
    assert m.batch(1) == []

  async def test_gives_identical_same_day_same_amount_transactions_distinct_stable_ids(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [page(amount="250", booking_date="2024-06-15"), page(amount="250", booking_date="2024-06-15")], "rawPages": ["{}"]}
    counter = iter(range(100))
    convert = by_amount(-1, "Kaffe")
    m.convert_impl = lambda tx, c: {**convert(tx, c), "id": f"bank-id-{next(counter)}"}
    await run(session, m, make_account(), "2024-06-01", "2024-06-30")
    assert m.ids() == ["eb_acc-uid-1_2024-06-15_-25000_0", "eb_acc-uid-1_2024-06-15_-25000_1"]

  async def test_prefers_iban_over_uid_for_the_external_id_account_scope(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [page(amount="100", booking_date="2024-06-15")], "rawPages": ["{}"]}
    m.convert_impl = lambda tx, _c: converted()
    await run(session, m, make_account(iban="SE4550000000058398257466"), "2024-06-01", "2024-06-30")
    assert m.ids() == ["eb_SE4550000000058398257466_2024-06-15_10000_0"]

  async def test_normalizes_iban_whitespace_and_case_so_the_scope_is_stable(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [page(amount="100", booking_date="2024-06-15")], "rawPages": ["{}"]}
    m.convert_impl = lambda tx, _c: converted()
    await run(session, m, make_account(iban="se45 5000 0000 0583 9825 7466"), "2024-06-01", "2024-06-30")
    assert m.ids() == ["eb_SE4550000000058398257466_2024-06-15_10000_0"]

  async def test_keeps_external_ids_identical_across_a_uid_change_when_dedup_scope_is_preserved(self, session: AsyncSession, m: Mocks) -> None:
    m.convert_impl = lambda tx, _c: converted()
    m.fetch_results = [
      {"transactions": [page(amount="100", booking_date="2024-06-15")], "rawPages": ["{}"]},
      {"transactions": [page(amount="100", booking_date="2024-06-15")], "rawPages": ["{}"]},
    ]
    await run(session, m, make_account(uid="uid-before-renewal", dedup_scope="uid-before-renewal"), "2024-06-01", "2024-06-30")
    await run(session, m, make_account(uid="uid-after-renewal", dedup_scope="uid-before-renewal"), "2024-06-01", "2024-06-30")
    assert m.ids(0) == ["eb_uid-before-renewal_2024-06-15_10000_0"]
    assert m.ids(1) == m.ids(0)

  async def test_prefers_dedup_scope_over_both_iban_and_uid(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [page(amount="100", booking_date="2024-06-15")], "rawPages": ["{}"]}
    m.convert_impl = lambda tx, _c: converted()
    await run(session, m, make_account(iban="SE4550000000058398257466", dedup_scope="pinned-scope"), "2024-06-01", "2024-06-30")
    assert m.ids() == ["eb_pinned-scope_2024-06-15_10000_0"]

  async def test_stamps_dedup_scope_with_the_scope_used(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [page(amount="100", booking_date="2024-06-15")], "rawPages": ["{}"]}
    m.convert_impl = lambda tx, _c: converted()
    with_iban = make_account(iban="se45 5000 0000 0583 9825 7466")
    await run(session, m, with_iban, "2024-06-01", "2024-06-30")
    assert with_iban["dedup_scope"] == "SE4550000000058398257466"
    without_iban = make_account()
    await run(session, m, without_iban, "2024-06-01", "2024-06-30")
    assert without_iban["dedup_scope"] == "acc-uid-1"

  async def test_reproduces_the_same_set_of_external_ids_when_a_re_sync_returns_a_different_order(self, session: AsyncSession, m: Mocks) -> None:
    counter = iter(range(100))
    convert = by_amount(-1, "Lunch")
    m.convert_impl = lambda tx, c: {**convert(tx, c), "id": f"bank-{next(counter)}"}
    m.fetch_results = [
      {"transactions": [page(amount="250", booking_date="2024-06-15"), page(amount="250", booking_date="2024-06-15")], "rawPages": ["{}"]},
      {"transactions": [page(amount="250", booking_date="2024-06-15"), page(amount="250", booking_date="2024-06-15")], "rawPages": ["{}"]},
    ]
    await run(session, m, make_account(), "2024-06-01", "2024-06-30")
    await run(session, m, make_account(), "2024-03-01", "2024-06-30")
    assert set(m.ids(0)) == set(m.ids(1))
    assert len(m.ids(0)) == 2

  async def test_returns_the_min_max_booking_date_the_aspsp_returned(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {
      "transactions": [
        page(amount="100", booking_date="2026-04-15"),
        page(amount="200", booking_date="2026-02-20"),
        page(amount="300", booking_date="2026-05-10"),
      ],
      "rawPages": ["{}"],
    }
    m.convert_impl = by_amount()
    result = await run(session, m, make_account(), "2026-02-13", "2026-05-13")
    assert result["returnedMinBookingDate"] == "2026-02-20"
    assert result["returnedMaxBookingDate"] == "2026-05-10"

  async def test_returns_undefined_min_max_when_no_transactions_came_back(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [], "rawPages": []}
    result = await run(session, m, make_account(), "2026-02-13", "2026-05-13")
    assert "returnedMinBookingDate" not in result
    assert "returnedMaxBookingDate" not in result

  async def test_hands_the_accepted_history_width_to_the_fetch_and_records_the_widest_window(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [], "rawPages": ["{}"], "requestedDateFrom": "2026-04-27", "effectiveDateFrom": "2026-06-26", "narrowed": True}
    account = make_account(accepted_history_days=30)
    with capture_logs() as logs:
      result = await run(session, m, account, "2026-04-27", "2026-08-19")
    assert m.fetch_calls == [("acc-uid-1", "2026-04-27", "2026-08-19", None, {"acceptedHistoryDays": 30})]
    # 2026-06-26 .. 2026-08-19 = 54 days: wider than the 30 on record.
    assert account["accepted_history_days"] == 54
    assert result["requestedFromDate"] == "2026-04-27"
    assert result["effectiveFromDate"] == "2026-06-26"
    assert result["historyNarrowed"] is True
    warned = [e for e in logs if e["event"] == "[enable-banking] Bank refused the requested history window; synced a narrower one"]
    assert warned and warned[0]["log_level"] == "warning"
    assert warned[0]["requestedFromDate"] == "2026-04-27"
    assert warned[0]["effectiveFromDate"] == "2026-06-26"

  async def test_never_shrinks_accepted_history_days(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [], "rawPages": ["{}"], "requestedDateFrom": "2026-08-12", "effectiveDateFrom": "2026-08-12", "narrowed": False}
    account = make_account(accepted_history_days=90)
    result = await run(session, m, account, "2026-08-12", "2026-08-19")
    assert account["accepted_history_days"] == 90
    assert result["historyNarrowed"] is False
    assert result["effectiveFromDate"] == "2026-08-12"

  async def test_leaves_accepted_history_days_alone_when_the_fetch_reports_no_effective_window(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [], "rawPages": ["{}"]}
    account = make_account()
    result = await run(session, m, account, "2026-08-12", "2026-08-19")
    assert "accepted_history_days" not in account
    assert result["historyNarrowed"] is False
    assert "effectiveFromDate" not in result

  async def test_passes_the_verified_route_into_ingestion(self, session: AsyncSession, m: Mocks) -> None:
    async def eur_route(*_: Any) -> dict[str, Any]:
      return {
        "connectionId": CONNECTION_ID,
        "accountUid": "eur-acc",
        "currency": "EUR",
        "sessionId": "session",
        "cashAccountId": "eur-cash",
        "ledgerAccount": "1932",
        "token": "route-token",
      }

    m.route_impl = eur_route
    m.fetch_default = {"transactions": [page(amount="100", currency="EUR", booking_date="2026-04-01")], "rawPages": ["{}"]}
    m.convert_impl = lambda tx, _c: converted(date="2026-04-01", booking_date="2026-04-01", currency="EUR", description="EUR purchase")
    await run(session, m, make_account(uid="eur-acc", currency="EUR", ledger_account="1932"), "2026-02-13", "2026-05-13")
    options = m.ingest_calls[0][4]
    assert options["settlementAccount"] == "1932"
    assert options["bankRoute"]["cashAccountId"] == "eur-cash"
    assert options["bankRoute"]["token"] == "route-token"

  async def test_skips_the_balance_call_when_the_stored_balance_is_fresher_than_12_hours(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [], "rawPages": []}
    fresh_at = iso(-timedelta(hours=1))
    account = make_account(balance=500, balance_updated_at=fresh_at)
    await run(session, m, account, "2026-01-01", "2026-06-01")
    assert m.balance_calls == []
    assert account["balance"] == 500
    assert account["balance_updated_at"] == fresh_at

  async def test_refreshes_the_balance_when_the_stored_balance_is_older_than_12_hours(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [], "rawPages": []}

    async def balance() -> Any:
      return {"amount": 1234.56, "referenceDate": "2026-06-01", "type": "CLBD", "available": 1100.5}

    m.balance_impl = balance
    stale_at = iso(-timedelta(hours=13))
    account = make_account(balance=500, balance_updated_at=stale_at)
    await run(session, m, account, "2026-01-01", "2026-06-01")
    assert m.balance_calls == ["acc-uid-1"]
    assert account["balance"] == 1234.56
    assert account["available_balance"] == 1100.5
    assert account["balance_updated_at"] != stale_at

  async def test_keeps_the_previous_balance_and_timestamp_when_the_bank_reports_no_balances(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [], "rawPages": []}

    async def none() -> Any:
      return None

    m.balance_impl = none
    stale_at = iso(-timedelta(hours=13))
    account = make_account(balance=500, available_balance=480, balance_updated_at=stale_at)
    await run(session, m, account, "2026-01-01", "2026-06-01")
    assert len(m.balance_calls) == 1
    assert account["balance"] == 500
    assert account["available_balance"] == 480
    assert account["balance_updated_at"] == stale_at

  async def test_clears_a_stored_available_balance_when_the_refresh_reports_none(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [], "rawPages": []}

    async def booked_only() -> Any:
      return {"amount": 1234.56, "referenceDate": "2026-06-01", "type": "CLBD", "available": None}

    m.balance_impl = booked_only
    account = make_account(balance=500, available_balance=480, balance_updated_at=iso(-timedelta(hours=13)))
    await run(session, m, account, "2026-01-01", "2026-06-01")
    assert account["balance"] == 1234.56
    assert "available_balance" not in account

  async def test_treats_a_future_balance_updated_at_as_stale_and_refreshes(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [], "rawPages": []}

    async def balance() -> Any:
      return {"amount": 1234.56, "referenceDate": "2026-06-01", "type": "CLBD"}

    m.balance_impl = balance
    future_at = iso(timedelta(hours=1))
    account = make_account(balance=500, balance_updated_at=future_at)
    await run(session, m, account, "2026-01-01", "2026-06-01")
    assert m.balance_calls == ["acc-uid-1"]
    assert account["balance"] == 1234.56
    assert account["balance_updated_at"] != future_at

  async def test_attempts_a_balance_refresh_when_no_timestamp_is_stored(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [], "rawPages": []}
    account = make_account()
    await run(session, m, account, "2026-01-01", "2026-06-01")
    # The default rejects the call: the sync survives it and leaves the timestamp unset.
    assert len(m.balance_calls) == 1
    assert "balance_updated_at" not in account

  async def test_uses_the_verified_destination_when_the_cached_account_has_no_ledger(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [page(amount="100", booking_date="2026-04-01")], "rawPages": ["{}"]}
    m.convert_impl = lambda tx, _c: converted(date="2026-04-01", booking_date="2026-04-01", description="SEK purchase")
    await run(session, m, make_account(), "2026-02-13", "2026-05-13")
    assert m.ingest_calls[0][4]["settlementAccount"] == "1930"
