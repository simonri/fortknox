"""Port of src/extensions/general/enable-banking/lib/__tests__/sync.test.ts (53 cases): syncAccountTransactions on the
direct Enable Banking path.

The TS mocked api-client (getAllTransactionsWithRaw, convertTransaction, getAccountBalance), uploadDocument,
recordBankFeedPageArrival and resolveBankIngestRoute, and injected the ingest function. Here the same seams are replaced on their modules
(api_client, document_service, bank_feed_page_arrival, ingest_route) and `ingest` is a recorder; bankConnectorMode (mcp's stub) answers None,
the direct path. Each archive upload runs in a savepoint, so the session is the real test session. console.error/warn
spies are structlog's capture_logs.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from api.bookkeeping import document_service
from api.mcp import service as connect
from api.open_banking import api_client, ingest_route
from api.open_banking.sync import booked_date_of, not_booked_reasons, sync_account_transactions
from api.tests.banking.eb_fakes import fake_connect_codes
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.transactions import bank_feed_page_arrival
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

USER_ID = "user-1"
COMPANY_ID = "company-1"
CONNECTION_ID = "conn-1"
REAL_CONVERT_TRANSACTION = api_client.convert_transaction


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
    self.balance_calls: list[tuple[Any, ...]] = []
    self.balance_impl: Any = self._reject_balance
    self.uploads: list[tuple[Any, ...]] = []
    self.upload_error: Exception | None = None
    self.arrivals: list[dict[str, Any]] = []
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

    async def get_account_balance(*args: Any) -> Any:
      self.balance_calls.append(args)
      return await self.balance_impl()

    async def upload_document(*args: Any) -> Any:
      self.uploads.append(args)
      if self.upload_error is not None:
        raise self.upload_error
      return {"id": f"doc-{args[3]['name'].removesuffix('.json').rsplit('_', 1)[1]}"}

    async def record_page_arrival(_session: Any, **fields: Any) -> None:
      self.arrivals.append(fields)

    monkeypatch.setattr(ingest_route, "resolve_bank_ingest_route", resolve)
    monkeypatch.setattr(api_client, "get_all_transactions_with_raw", get_all_transactions_with_raw)
    monkeypatch.setattr(api_client, "convert_transaction", convert_transaction)
    monkeypatch.setattr(api_client, "get_account_balance", get_account_balance)
    monkeypatch.setattr(document_service, "upload_document", upload_document)
    monkeypatch.setattr(bank_feed_page_arrival, "record_bank_feed_page_arrival", record_page_arrival)
    fake_if_stubbed(monkeypatch, connect, "bank_connector_mode", lambda company_id=None: None)
    fake_connect_codes(monkeypatch)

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


@pytest.mark.asyncio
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
    # Each archived page is recorded as a bank_feed arrival.
    assert m.arrivals == [
      {
        "company_id": COMPANY_ID,
        "user_id": USER_ID,
        "document_id": f"doc-p{number}",
        "connection_id": CONNECTION_ID,
        "account_uid": "acc-uid-1",
        "page": number,
        "aggregator": "enable_banking",
      }
      for number in (1, 2)
    ]

  async def test_links_every_row_to_the_archived_page_it_came_in_and_keeps_the_bank_fields(self, session: AsyncSession, m: Mocks) -> None:
    page1 = [page(amount="100", entry_reference="E1", booking_date="2024-06-15"), page(amount="150", booking_date=None)]  # the second is pending: skipped
    page2 = [page(amount="200", entry_reference="E3", booking_date="2024-06-16")]
    m.fetch_default = {"transactions": [*page1, *page2], "rawPages": [json.dumps({"transactions": page1}), json.dumps({"transactions": page2})]}
    m.convert_impl = lambda tx, _c: converted(
      id=tx.get("entry_reference") or "x",
      amount=float(tx["transaction_amount"]["amount"]),
      reference=f"OCR-{tx.get('entry_reference')}",
      value_date="2024-06-17",
      provider_transaction_id=tx.get("entry_reference"),
    )
    await run(session, m, make_account(), "2024-01-01", "2024-12-31")
    rows = m.batch()
    assert [(r["raw_document_id"], r["provider_transaction_id"], r["value_date"], r["reference"]) for r in rows] == [
      ("doc-p1", "E1", "2024-06-17", "OCR-E1"),
      ("doc-p2", "E3", "2024-06-17", "OCR-E3"),
    ]

  async def test_links_no_row_to_a_page_whose_archive_failed(self, session: AsyncSession, m: Mocks) -> None:
    rows = [page(amount="100", booking_date="2024-06-15")]
    m.fetch_default = {"transactions": rows, "rawPages": [json.dumps({"transactions": rows})]}
    m.convert_impl = lambda tx, _c: converted()
    m.upload_error = RuntimeError("storage down")
    await run(session, m, make_account(), "2024-01-01", "2024-12-31")
    assert m.batch()[0]["raw_document_id"] is None
    assert m.arrivals == []

  async def test_completes_sync_even_if_upload_document_throws(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [page(amount="100")], "rawPages": ['{"transactions":[]}']}
    m.convert_impl = lambda tx, _c: converted()
    m.upload_error = RuntimeError("Storage error")
    with capture_logs() as logs:
      result = await run(session, m, make_account(), "2024-01-01", "2024-12-31")
    assert result["imported"] == 1
    assert result["errors"] == 0
    # The rows landed without their BFL 7 kap evidence, for good: an error that reaches error tracking.
    errors = [entry for entry in logs if entry["log_level"] == "error" and entry["event"] == "raw bank response page not archived"]
    assert len(errors) == 1
    assert isinstance(errors[0]["error"], Exception)
    assert (errors[0]["connectionId"], errors[0]["companyId"], errors[0]["page"]) == (CONNECTION_ID, COMPANY_ID, 1)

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
    result = await run(session, m, make_account(), "2026-01-01", "2026-06-01")
    batch = m.batch()
    assert len(batch) == 1
    assert batch[0]["date"] == "2026-03-01"
    assert batch[0]["external_id"] == "eb_acc-uid-1_2026-03-01_-7500_0"
    # The skipped entry is counted, so an empty sync can say why (PH 221).
    assert result["notBooked"] == 1

  async def test_says_in_its_log_why_each_entry_was_skipped(self, session: AsyncSession, m: Mocks) -> None:
    # The bank's status and which dates the entry carried, never a value (PH 221).
    m.convert_impl = by_amount(-1, "T")
    m.fetch_default = {
      "transactions": [
        # No status and no booking_date: nothing says it is settled.
        page(amount="50", value_date="2026-10-31", transaction_date="2026-10-31"),
        page(amount="60", value_date="2026-11-03", transaction_date="2026-11-03"),
        page(amount="70", status="PDNG", booking_date="2026-11-05", value_date="2026-11-05"),
        page(amount="75", status="BOOK", booking_date="2026-11-04"),
      ],
      "rawPages": ["{}"],
    }
    with capture_logs() as logs:
      result = await run(session, m, make_account(), "2026-10-30", "2026-11-06")
    assert result["notBooked"] == 3
    skipped = [e for e in logs if e["event"] == "[enable-banking] Skipped pending transactions (not booked or no booking_date)"]
    assert [(e["log_level"], e["skippedPending"], e["total"], e["reasons"]) for e in skipped] == [
      ("info", 3, 4, {"NONE/value_date+transaction_date": 2, "PDNG/booking_date+value_date": 1})
    ]

  async def test_reports_no_unbooked_entries_when_every_entry_is_booked(self, session: AsyncSession, m: Mocks) -> None:
    m.convert_impl = by_amount(-1, "T")
    m.fetch_default = {"transactions": [page(amount="75", booking_date="2026-03-01")], "rawPages": ["{}"]}
    assert "notBooked" not in await run(session, m, make_account(), "2026-01-01", "2026-06-01")

  async def test_skips_entries_the_bank_marks_as_not_booked_even_when_they_carry_a_booking_date(self, session: AsyncSession, m: Mocks) -> None:
    # Svea dates its pending card purchases, in the purchase's own currency.
    convert = by_amount(-1, "T")
    m.convert_impl = lambda tx, c: {**convert(tx, c), "currency": tx["transaction_amount"]["currency"]}
    m.fetch_default = {
      "transactions": [
        page(amount="75", status="BOOK", booking_date="2026-10-12"),
        page(amount="20", currency="USD", status="PDNG", booking_date="2026-10-11"),  # pending, dated: skipped
        page(amount="30", status="hold", booking_date="2026-10-11"),  # held: skipped
        page(amount="40", status="OTHR", booking_date="2026-10-10"),  # other: the date rule stands
        page(amount="50", booking_date="2026-10-09"),  # no status: the date rule stands
      ],
      "rawPages": ["{}"],
    }
    await run(session, m, make_account(), "2026-10-01", "2026-10-15")
    assert [(r["date"], r["currency"]) for r in m.batch()] == [("2026-10-12", "SEK"), ("2026-10-10", "SEK"), ("2026-10-09", "SEK")]

  async def test_imports_entries_marked_book_without_a_booking_date_dated_by_value_date_else_transaction_date(self, session: AsyncSession, m: Mocks) -> None:
    # PayPal sends every settled entry as status BOOK with only a transaction_date (crm#1767). 2099-01-01 is
    # convertTransaction's own fallback, never the ledger date.
    m.convert_impl = lambda tx, _c: converted(date="2099-01-01", booking_date="2099-01-01", amount=-float(tx["transaction_amount"]["amount"]), description="T")
    m.fetch_default = {
      "transactions": [
        page(amount="10", status="BOOK", transaction_date="2026-11-02"),
        page(amount="20", status="book", value_date="2026-11-04", transaction_date="2026-11-03"),
        page(amount="30", status="RJCT", transaction_date="2026-11-05"),  # rejected: skipped
        page(amount="40", status="PDNG", transaction_date="2026-11-06"),  # pending: skipped
        page(amount="50", status="BOOK"),  # no date at all: skipped
      ],
      "rawPages": ["{}"],
    }
    result = await run(session, m, make_account(), "2026-11-01", "2026-11-08")
    assert [(r["date"], r["amount"]) for r in m.batch()] == [("2026-11-02", -10), ("2026-11-04", -20)]
    assert m.ids()[0] == "eb_acc-uid-1_2026-11-02_-1000_0"
    assert result["notBooked"] == 3
    assert (result["returnedMinBookingDate"], result["returnedMaxBookingDate"]) == ("2026-11-02", "2026-11-04")

  async def test_skips_nordeas_card_holds_from_its_booked_list_and_only_those(self, session: AsyncSession, m: Mocks) -> None:
    # Nordea lists a card purchase that has not settled among its booked rows, its text starting "Reservation "; the
    # purchase itself arrives later as its own row (crm#2076).
    m.convert_impl = REAL_CONVERT_TRANSACTION

    def row(amount: str, text: str, day: str) -> dict[str, Any]:
      return page(amount=amount, status="BOOK", credit_debit_indicator="DBIT", booking_date=day, value_date=day, remittance_information=[text])

    m.fetch_default = {
      "transactions": [
        row("272.00", "Reservation Kortköp FACEBK *7K4XZ2PQ9M", "2026-11-21"),
        row("341.64", "Kortköp 261119 KAFFEROSTERIET", "2026-11-20"),
        # A settled purchase at a merchant whose name carries the word.
        row("24.50", "Kortköp 260824 Hotel Reservation", "2026-08-25"),
      ],
      "rawPages": ["{}"],
    }
    nordea = await run(session, m, make_account(), "2026-08-01", "2026-11-21", {"bankName": "Nordea"})
    assert [r["description"] for r in m.batch()] == ["Kortköp 261119 KAFFEROSTERIET", "Kortköp 260824 Hotel Reservation"]
    assert nordea["notBooked"] == 1
    assert nordea["returnedMaxBookingDate"] == "2026-11-20"
    # Another bank's row with the same text is its own booked row.
    await run(session, m, make_account(), "2026-08-01", "2026-11-21", {"bankName": "Handelsbanken"})
    assert len(m.batch(1)) == 3

  async def test_tells_ingest_how_the_banks_card_holds_read(self, session: AsyncSession, m: Mocks) -> None:
    # So a hold stored before never takes a purchase (crm#2076).
    m.fetch_default = {"transactions": [], "rawPages": []}
    for options in ({"bankName": "Nordea"}, {"bankName": "Handelsbanken"}, None):
      await run(session, m, make_account(), "2026-11-13", "2026-11-21", options)
    nordea, handelsbanken, unnamed = (call[4].get("isNotBooked") for call in m.ingest_calls)
    assert nordea("Reservation Kortköp FACEBK *7K4XZ2PQ9M") is True
    assert nordea("Kortköp 261119 KAFFEROSTERIET") is False
    assert handelsbanken("Reservation Kortköp FACEBK *7K4XZ2PQ9M") is False
    assert unnamed is None

  async def test_reports_the_rows_ingest_set_aside_as_another_currency_and_the_rest_of_the_sync_stands(self, session: AsyncSession, m: Mocks) -> None:
    m.convert_impl = lambda tx, _c: converted(amount=-float(tx["transaction_amount"]["amount"]), currency=tx["transaction_amount"]["currency"])
    m.fetch_default = {
      "transactions": [
        page(amount=amount, currency=currency, status="BOOK", transaction_date="2026-11-02")
        for amount, currency in (("10", "SEK"), ("20", "USD"), ("30", "EUR"))
      ],
      "rawPages": ["{}"],
    }
    m.ingest_result = {**m.ingest_result, "other_currency": {"USD": 1, "EUR": 1}}
    result = await run(session, m, make_account(), "2026-11-01", "2026-11-08")
    # Every row goes to ingest with its own currency; the route decides there.
    assert [r["currency"] for r in m.batch()] == ["SEK", "USD", "EUR"]
    assert (result["imported"], result["errors"], result["otherCurrency"]) == (1, 0, 2)

  async def test_omits_other_currency_when_every_row_is_in_the_account_currency(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [], "rawPages": []}
    assert "otherCurrency" not in await run(session, m, make_account(), "2026-11-01", "2026-11-08")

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

  async def test_passes_on_a_read_the_bank_had_not_finished_as_truncated(self, session: AsyncSession, m: Mocks) -> None:
    # PH 195: the read stopped at the page cap while the bank still had pages.
    m.fetch_default = {
      "transactions": [],
      "rawPages": ['{"transactions":[],"continuation_key":"k"}'],
      "requestedDateFrom": "2025-10-20",
      "effectiveDateFrom": "2025-10-20",
      "narrowed": False,
      "truncated": True,
    }
    assert (await run(session, m, make_account(), "2025-10-20", "2026-10-20"))["truncated"] is True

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
      return {"amount": 1234.56, "referenceDate": "2026-05-31", "type": "closingBooked", "available": 1100.5}

    m.balance_impl = balance
    stale_at = iso(-timedelta(hours=13))
    account = make_account(balance=500, balance_updated_at=stale_at)
    await run(session, m, account, "2026-01-01", "2026-06-01")
    assert m.balance_calls == [("acc-uid-1", None, "SEK")]
    assert account["balance"] == 1234.56
    assert account["available_balance"] == 1100.5
    assert account["balance_updated_at"] != stale_at
    assert account["balance_reference"] == {"date": "2026-05-31", "type": "closingBooked"}

  async def test_keeps_the_previous_balance_and_timestamp_when_the_bank_reports_no_balances(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [], "rawPages": []}

    async def none() -> Any:
      return None

    m.balance_impl = none
    stale_at = iso(-timedelta(hours=13))
    reference = {"date": "2026-05-01", "type": "closingBooked", "fetched_at": stale_at}
    account = make_account(balance=500, available_balance=480, balance_updated_at=stale_at, balance_reference=reference)
    await run(session, m, account, "2026-01-01", "2026-06-01")
    assert len(m.balance_calls) == 1
    assert account["balance"] == 500
    assert account["available_balance"] == 480
    assert account["balance_updated_at"] == stale_at
    assert account["balance_reference"] == {"date": "2026-05-01", "type": "closingBooked", "fetched_at": stale_at}

  async def test_clears_a_stored_available_balance_when_the_refresh_reports_none(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [], "rawPages": []}

    async def booked_only() -> Any:
      return {"amount": 1234.56, "referenceDate": None, "type": "ITBD", "available": None}

    m.balance_impl = booked_only
    stale_at = iso(-timedelta(hours=13))
    account = make_account(
      balance=500,
      available_balance=480,
      balance_updated_at=stale_at,
      balance_reference={"date": "2026-05-01", "type": "closingBooked", "fetched_at": stale_at},
    )
    await run(session, m, account, "2026-01-01", "2026-06-01")
    assert account["balance"] == 1234.56
    assert "available_balance" not in account
    # No day from the bank: the old day must not date the new balance.
    assert account["balance_reference"] is None

  async def test_treats_a_future_balance_updated_at_as_stale_and_refreshes(self, session: AsyncSession, m: Mocks) -> None:
    m.fetch_default = {"transactions": [], "rawPages": []}

    async def balance() -> Any:
      return {"amount": 1234.56, "referenceDate": "2026-06-01", "type": "closingBooked", "available": None}

    m.balance_impl = balance
    future_at = iso(timedelta(hours=1))
    account = make_account(balance=500, balance_updated_at=future_at)
    await run(session, m, account, "2026-01-01", "2026-06-01")
    assert m.balance_calls == [("acc-uid-1", None, "SEK")]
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


def swish(ref: str | None, text: str) -> dict[str, Any]:
  return page(amount="250", entry_reference=ref, booking_date="2026-06-15", text=text)


@pytest.mark.asyncio
class TestABankEntryTheResponseServesMoreThanOnce:
  """crm#1295."""

  async def _sync(self, session: AsyncSession, m: Mocks, pages: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    m.convert_impl = lambda tx, _c: converted(
      id=tx["entry_reference"] or "x",
      date=tx["booking_date"],
      booking_date=tx["booking_date"],
      amount=float(tx["transaction_amount"]["amount"]),
      description=tx["text"],
      provider_transaction_id=tx["entry_reference"],
    )
    m.fetch_results = [{"transactions": [tx for rows in pages for tx in rows], "rawPages": [json.dumps({"transactions": rows}) for rows in pages]}]
    await run(session, m, make_account(), "2026-06-01", "2026-06-30")
    return m.batch(-1)

  async def test_ingests_each_entry_once_when_a_later_page_repeats_rows_of_an_earlier_one(self, session: AsyncSession, m: Mocks) -> None:
    rows = await self._sync(session, m, [[swish("E3", "Swish ref-3"), swish("E2", "Swish ref-2")], [swish("E2", "Swish ref-2"), swish("E1", "Swish ref-1")]])
    # The kept copy stays linked to the page it first came in.
    assert [(r["provider_transaction_id"], r["external_id"], r["raw_document_id"]) for r in rows] == [
      ("E3", "eb_acc-uid-1_2026-06-15_25000_0", "doc-p1"),
      ("E2", "eb_acc-uid-1_2026-06-15_25000_1", "doc-p1"),
      ("E1", "eb_acc-uid-1_2026-06-15_25000_2", "doc-p2"),
    ]

  async def test_mints_the_same_ids_as_a_response_without_the_repeat_so_a_re_sync_dedupes(self, session: AsyncSession, m: Mocks) -> None:
    clean = await self._sync(session, m, [[swish("E3", "Swish ref-3"), swish("E2", "Swish ref-2"), swish("E1", "Swish ref-1")]])
    repeated = await self._sync(
      session,
      m,
      [[swish("E3", "Swish ref-3"), swish("E2", "Swish ref-2")], [swish("E2", "Swish ref-2"), swish("E3", "Swish ref-3"), swish("E1", "Swish ref-1")]],
    )
    assert [r["external_id"] for r in repeated] == [r["external_id"] for r in clean]

  async def test_keeps_two_equal_swish_payments_on_the_same_day_the_bank_ids_differ(self, session: AsyncSession, m: Mocks) -> None:
    rows = await self._sync(session, m, [[swish("E1", "Swish"), swish("E2", "Swish")]])
    assert [r["external_id"] for r in rows] == ["eb_acc-uid-1_2026-06-15_25000_0", "eb_acc-uid-1_2026-06-15_25000_1"]

  async def test_keeps_identical_rows_the_bank_sent_without_an_id(self, session: AsyncSession, m: Mocks) -> None:
    assert len(await self._sync(session, m, [[swish(None, "Swish"), swish(None, "Swish")]])) == 2


SIGNER = {"personalNumber": None, "ipAddress": "203.0.113.7", "userAgent": "Mozilla/5.0 test"}
PSU = {"Psu-Ip-Address": "203.0.113.7", "Psu-User-Agent": "Mozilla/5.0 test"}


@pytest.mark.asyncio
class TestThePersonAsking:
  async def _sync(self, session: AsyncSession, m: Mocks, options: Any = None) -> None:
    m.fetch_default = {"transactions": [], "rawPages": []}
    await run(session, m, make_account(), "2026-07-01", "2026-10-01", options)

  async def test_reads_transactions_and_the_balance_with_the_psu_headers_when_a_person_asked(self, session: AsyncSession, m: Mocks) -> None:
    await self._sync(session, m, {"signer": SIGNER})
    assert m.fetch_calls == [("acc-uid-1", "2026-07-01", "2026-10-01", None, {"acceptedHistoryDays": None, "psu": PSU})]
    assert m.balance_calls == [("acc-uid-1", PSU, "SEK")]

  async def test_reads_in_the_background_without_a_person(self, session: AsyncSession, m: Mocks) -> None:
    await self._sync(session, m)
    assert "psu" not in m.fetch_calls[0][4]
    assert m.balance_calls[0][1] is None

  async def test_reads_in_the_background_when_the_person_cannot_be_named_in_full(self, session: AsyncSession, m: Mocks) -> None:
    await self._sync(session, m, {"signer": {**SIGNER, "userAgent": None}})
    assert "psu" not in m.fetch_calls[0][4]


class TestBookedDateOf:
  """crm#1767."""

  def test_books_a_dated_entry_unless_the_bank_marks_it_as_not_booked(self) -> None:
    assert booked_date_of({"booking_date": " 2026-11-02 "}) == "2026-11-02"
    assert booked_date_of({"status": "OTHR", "booking_date": "2026-11-02"}) == "2026-11-02"
    assert booked_date_of({"status": "PDNG", "booking_date": "2026-11-02"}) is None
    assert booked_date_of({"status": "RJCT", "transaction_date": "2026-11-02"}) is None

  def test_books_an_entry_marked_book_without_a_booking_date_on_its_value_date_else_its_transaction_date(self) -> None:
    assert booked_date_of({"status": "BOOK", "value_date": "2026-11-04", "transaction_date": "2026-11-03"}) == "2026-11-04"
    assert booked_date_of({"status": "BOOK", "transaction_date": "2026-11-03"}) == "2026-11-03"
    assert booked_date_of({"status": " book ", "value_date": "", "transaction_date": "2026-11-03"}) == "2026-11-03"
    assert booked_date_of({"status": "BOOK"}) is None

  def test_dates_a_booking_time_with_an_offset_on_the_swedish_day_it_fell_on(self) -> None:
    assert booked_date_of({"booking_date": "2026-08-31T22:01:00Z"}) == "2026-09-01"
    assert booked_date_of({"booking_date": "2026-11-16T00:01:00+01:00"}) == "2026-11-16"
    assert booked_date_of({"status": "BOOK", "value_date": "2026-11-15T23:30:00Z"}) == "2026-11-16"

  def test_keeps_an_undated_entry_without_that_status_out(self) -> None:
    assert booked_date_of({"value_date": "2026-11-04"}) is None
    assert booked_date_of({"status": "OTHR", "transaction_date": "2026-11-03"}) is None
    assert booked_date_of({"booking_date": None, "value_date": None, "transaction_date": None}) is None


class TestNotBookedReasons:
  """PH 221."""

  def test_counts_by_status_and_the_dates_present_and_never_logs_a_status_the_bank_made_up_verbatim(self) -> None:
    entries: list[dict[str, Any]] = [
      {"status": " book ", "value_date": "2026-10-31"},
      {"status": "PDNG", "booking_date": "2026-11-05", "value_date": "2026-11-05", "transaction_date": "2026-11-04"},
      {"status": "weird-status-123", "booking_date": ""},
      {},
    ]
    assert not_booked_reasons(entries) == {
      "BOOK/value_date": 1,
      "PDNG/booking_date+value_date+transaction_date": 1,
      "OTHER/no_dates": 1,
      "NONE/no_dates": 1,
    }
