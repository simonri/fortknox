"""Port of src/lib/bank-feed/__tests__/sync.test.ts (20 cases, and the savepoint around the archive): one Open Payments account's rows into the ledger
(api.transactions.bank_feed_sync). Connect, the archive, the arrival and ingest are replaced as in the TS."""

import re
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from api.bookkeeping import document_service
from api.common.logger import create_test_logger
from api.models.user import User
from api.transactions import bank_feed_connect, bank_feed_page_arrival, bank_feed_sync
from api.transactions import service as transactions_service
from api.transactions.bank_feed_account_scope import account_dedup_scope
from api.transactions.bank_feed_errors import ConsentOverError
from api.transactions.bank_feed_sync import enrichment_of, map_bank_feed_rows, sync_open_payments_account
from api.transactions.external_id import build_stable_external_ids
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

PARTY = {"orgNumber": "5595386219", "accountContext": "corporate", "bic": "SWEDSESS"}
ROUTE = {
  "connectionId": "conn-1",
  "sessionId": "consent-1",
  "accountUid": "ACC003",
  "cashAccountId": "cash-1",
  "ledgerAccount": "1930",
  "currency": "SEK",
  "token": "t",
  "aggregator": "open_payments",
  "bic": "SWEDSESS",
}
NOW = datetime(2026, 10, 12, 10, tzinfo=UTC).timestamp() * 1000
IBAN = "SE8050000000052131234567"
INGESTED = {"imported": 1, "duplicates": 0, "errors": 0, "reconciled": 0, "auto_categorized": 0, "auto_matched_invoices": 0, "transaction_ids": ["tx-1"]}
PART = {"amount": -125.5, "currency": "SEK", "counterparty_name": "ICA Maxi", "invoice_numbers": [], "message": None, "provider_part_id": "P1"}


def row(**overrides: Any) -> dict[str, Any]:
  return {
    "booking_date": "2026-10-01",
    "amount": -125.5,
    "currency": "SEK",
    "description": "Kortköp ICA",
    "counterparty_name": "ICA Maxi",
    "counterparty_account": None,
    "reference": None,
    "merchant_category_code": "5411",
    "bank_transaction_code": "PMNT/CCRD",
    "proprietary_bank_transaction_code": None,
    **overrides,
  }


def page(rows: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
  return {"transactions": rows, "raw_pages": ['{"page":1}'], "skipped_pending": 0, "effective_date_from": None, "pages": 1, **extra}


class Connect:
  def __init__(self, answer: dict[str, Any] | Exception | None = None, balances: dict[str, Any] | Exception | None = None) -> None:
    self.answer = answer or page([row()])
    self.balances_answer = balances or {"booked": 1000, "available": 900}
    self.reads: list[tuple[str, dict[str, Any]]] = []
    self.balance_reads: list[tuple[str, dict[str, Any]]] = []

  async def sync_transactions(self, company_id: str, input_: dict[str, Any]) -> dict[str, Any]:
    self.reads.append((company_id, input_))
    if isinstance(self.answer, Exception):
      raise self.answer
    return self.answer

  async def balances(self, company_id: str, input_: dict[str, Any]) -> dict[str, Any]:
    self.balance_reads.append((company_id, input_))
    if isinstance(self.balances_answer, Exception):
      raise self.balances_answer
    return self.balances_answer


def account(**overrides: Any) -> dict[str, Any]:
  return {"uid": "ACC003", "currency": "SEK", "iban": IBAN, "usage": "ORGA", **overrides}


class World:
  def __init__(self, session: AsyncSession) -> None:
    self.session = session
    self.uploads: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
    self.upload_answers: list[str | Exception] = []
    self.arrivals: list[dict[str, Any]] = []
    self.ingests: list[tuple[str, str, list[dict[str, Any]], dict[str, Any]]] = []
    self.ingest_answers: list[dict[str, Any]] = []
    self.logged: list[dict[str, Any]] = []

  async def upload(self, _s: Any, user_id: str, company_id: str, file: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
    self.uploads.append((user_id, company_id, file, options))
    answer = self.upload_answers.pop(0) if self.upload_answers else "doc-1"
    if isinstance(answer, Exception):
      raise answer
    return {"id": answer}

  async def arrival(self, _s: Any, **fields: Any) -> None:
    self.arrivals.append(fields)

  async def ingest(self, _s: Any, company_id: str, user_id: str, rows: list[dict[str, Any]], options: dict[str, Any]) -> dict[str, Any]:
    self.ingests.append((company_id, user_id, rows, options))
    return self.ingest_answers.pop(0) if self.ingest_answers else dict(INGESTED)

  def errors(self) -> list[dict[str, Any]]:
    return [record for record in self.logged if record["level"] == "error"]

  async def sync(self, connect: Connect | None = None, stored_account: dict[str, Any] | None = None, **overrides: Any) -> dict[str, Any]:
    return await sync_open_payments_account(
      self.session,
      {
        "companyId": "co-1",
        "userId": "user-1",
        "connectionId": "conn-1",
        "account": account() if stored_account is None else stored_account,
        "fromDate": "2026-09-01",
        "toDate": "2026-10-12",
        "bankRoute": ROUTE,
        "party": PARTY,
        "connect": connect or Connect(),
        **overrides,
      },
    )


@pytest_asyncio.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> World:
  world = World(session)
  monkeypatch.setattr(document_service, "upload_document", world.upload)
  monkeypatch.setattr(bank_feed_page_arrival, "record_bank_feed_page_arrival", world.arrival)
  monkeypatch.setattr(transactions_service, "ingest_transactions", world.ingest)
  monkeypatch.setattr(bank_feed_sync, "archive_log", create_test_logger("bank-feed/sync", world.logged))
  return world


def mapped_rows(rows: Sequence[dict[str, Any]], stored_account: dict[str, Any] | None = None, pages: Sequence[str | None] = ("doc-1",)) -> dict[str, Any]:
  return map_bank_feed_rows(rows=rows, account=stored_account or account(iban="SE80 5000 0000 0521 3123 4567"), connection_id="conn-1", archived_page_ids=pages)


def ids_of(rows: Sequence[dict[str, Any]]) -> list[str]:
  return build_stable_external_ids("eb", IBAN, [{"date": r["booking_date"], "amount": r["amount"]} for r in rows])


def assert_has(actual: dict[str, Any], **expected: Any) -> None:
  assert {key: actual[key] for key in expected} == expected


class TestMapBankFeedRows:
  def test_mints_the_same_eb_external_ids_enable_banking_would_scoped_by_dedup_scope_else_the_iban_else_the_uid(self) -> None:
    assert account_dedup_scope({"uid": "u", "iban": "SE80 5000", "dedup_scope": "legacy"}) == "legacy"
    assert account_dedup_scope({"uid": "u", "iban": "se80 5000 0000"}) == "SE8050000000"
    assert account_dedup_scope({"uid": "u", "iban": None}) == "u"
    rows = [row(), row(amount=-125.5), row(booking_date="2026-10-02", amount=10)]
    mapped = mapped_rows(rows)
    assert [r["external_id"] for r in mapped["rows"]] == ids_of(rows)
    assert_has(mapped, scope=IBAN, minBookingDate="2026-10-01", maxBookingDate="2026-10-02")

  def test_drops_a_bank_entry_the_response_served_twice_and_keeps_equal_payments_the_bank_tells_apart(self) -> None:
    """crm#1295."""

    def swish(transaction_id: str, description: str) -> dict[str, Any]:
      return row(booking_date="2026-06-15", amount=250, description=description, provider_transaction_id=transaction_id)

    rows = [swish("T-1", "Swish ref-1"), swish("T-2", "Swish"), swish("T-1", "Swish ref-1"), swish("T-3", "Swish")]
    mapped = mapped_rows(rows)
    assert mapped["repeatsDropped"] == 1
    assert [r["provider_transaction_id"] for r in mapped["rows"]] == ["T-1", "T-2", "T-3"]
    assert [r["external_id"] for r in mapped["rows"]] == ids_of([rows[0], rows[1], rows[3]])

  def test_carries_what_open_payments_reports(self) -> None:
    [mapped] = mapped_rows(
      [
        row(
          value_date="2026-10-02",
          end_to_end_id="E2E-1",
          provider_transaction_id="T-1",
          counterparty_iban="se45 5000 0000 0583 9825 7466",
          counterparty_account="123456789",
          raw_page_index=0,
          reference="4711000000009",
        )
      ]
    )["rows"]
    assert_has(
      mapped,
      import_source="open_payments",
      bank_connection_id="conn-1",
      value_date="2026-10-02",
      end_to_end_id="E2E-1",
      provider_transaction_id="T-1",
      counterparty_iban="SE4550000000058398257466",
      counterparty_account="123456789",
      raw_document_id="doc-1",
      reference="4711000000009",
      mcc_code=5411,
      merchant_name="ICA Maxi",
      bank_transaction_code="PMNT/CCRD",
      currency="SEK",
    )

  def test_carries_the_daily_enrichment(self) -> None:
    enriched, plain = mapped_rows(
      [
        row(
          counterparty_org_number="5560160680",
          instructed_amount=-11.9,
          instructed_currency="eur",
          exchange_rate=11.26,
          balance_after=20500.5,
          is_enriched=True,
          parts=[PART],
        ),
        row(instructed_amount=-125.5, instructed_currency="SEK", exchange_rate=1),
      ]
    )["rows"]
    assert_has(
      enriched,
      counterparty_org_number="5560160680",
      instructed_amount=-11.9,
      instructed_currency="EUR",
      exchange_rate=11.26,
      balance_after=20500.5,
      is_enriched=True,
      # The Bankgirot split rides the row for ingest to store (bank_transaction_parts).
      parts=[PART],
    )
    nothing = dict.fromkeys(("counterparty_org_number", "instructed_amount", "instructed_currency", "exchange_rate", "balance_after", "is_enriched", "parts"))
    # In the account currency: no instructed amount, no rate, no split.
    assert_has(plain, **nothing)
    # An empty split (which the contract never sends) is no split, and a row an older service sends maps to nulls.
    assert mapped_rows([row(parts=[])])["rows"][0]["parts"] is None
    assert_has(mapped_rows([row()])["rows"][0], **nothing)

  def test_keeps_exchange_rate_for_the_riksbanken_rate_on_a_foreign_currency_account(self) -> None:
    [mapped] = mapped_rows(
      [row(currency="EUR", amount=-40, instructed_amount=-44.1, instructed_currency="USD", exchange_rate=0.907)],
      {"uid": "EUR1", "currency": "EUR", "iban": None},
    )["rows"]
    assert_has(mapped, currency="EUR", instructed_amount=-44.1, instructed_currency="USD", exchange_rate=None)

  def test_reads_an_iban_shaped_counterparty_account_as_the_iban_and_links_no_page_when_the_index_is_unknown(self) -> None:
    [mapped] = mapped_rows([row(counterparty_account="SE45 5000 0000 0583 9825 7466", end_to_end_id=None)])["rows"]
    assert_has(mapped, counterparty_iban="SE4550000000058398257466", counterparty_account=None, raw_document_id=None, end_to_end_id=None)

  def test_counts_the_rows_that_name_no_page_of_the_response_and_not_a_row_whose_page_the_archive_lost(self) -> None:
    mapped = mapped_rows(
      [
        row(raw_page_index=0),
        row(booking_date="2026-10-02"),
        row(booking_date="2026-10-03", raw_page_index=2),
        row(booking_date="2026-10-04", raw_page_index=1),
      ],
      pages=["doc-1", None],
    )
    assert [r["raw_document_id"] for r in mapped["rows"]] == ["doc-1", None, None, None]
    assert mapped["rowsWithoutPage"] == 2


HOLD = "Reservation Kortköp FACEBK *7K4XZ2PQ9M"
PURCHASE = "Kortköp 261119 KAFFEROSTERIET"


@pytest.mark.asyncio
class TestSyncOpenPaymentsAccount:
  async def test_asks_for_the_window_archives_every_page_ingests_with_the_route_and_refreshes_a_stale_balance(self, world: World) -> None:
    connect, stored = Connect(), account()
    result = await world.sync(connect, stored, now=NOW)
    assert connect.reads == [
      (
        "co-1",
        {
          "party": PARTY,
          "consentId": "consent-1",
          "accountUid": "ACC003",
          "accountCurrency": "SEK",
          "accountUsage": "ORGA",
          "dateFrom": "2026-09-01",
          "dateTo": "2026-10-12",
        },
      )
    ]
    [(user_id, company_id, file, options)] = world.uploads
    assert (user_id, company_id, options) == ("user-1", "co-1", {"upload_source": "api"})
    assert file == {"name": "psd2-response_conn-1_ACC003_2026-10-12T10-00-00-000Z_p1.json", "buffer": b'{"page":1}', "type": "application/json"}
    [(company_id, user_id, rows, ingest_options)] = world.ingests
    assert (company_id, user_id) == ("co-1", "user-1")
    assert_has(rows[0], import_source="open_payments", bank_connection_id="conn-1")
    assert ingest_options == {"bankRoute": ROUTE, "settlementAccount": "1930"}
    assert connect.balance_reads == [("co-1", {"party": PARTY, "consentId": "consent-1", "accountUid": "ACC003"})]
    assert_has(stored, dedup_scope=IBAN, balance=1000, available_balance=900, balance_updated_at="2026-10-12T10:00:00.000Z")
    assert_has(
      result,
      imported=1,
      duplicates=0,
      errors=0,
      transactionIds=["tx-1"],
      returnedMinBookingDate="2026-10-01",
      requestedFromDate="2026-09-01",
      historyNarrowed=False,
      truncated=False,
    )

  async def test_leaves_nordeas_card_holds_out_before_the_ids_are_built(self, world: World) -> None:
    """crm#2076, should Connect let one through."""
    rows = [row(amount=-129, description=HOLD), row(amount=-129, description=PURCHASE)]
    await world.sync(Connect(page(rows)), bankName="Nordea")
    await world.sync(Connect(page(rows)), bankName="Swedbank")
    nordea, swedbank = (ingest[2] for ingest in world.ingests)
    assert [r["description"] for r in nordea] == [PURCHASE]
    # The purchase takes the index the hold would have taken.
    assert re.search(r"_0$", nordea[0]["external_id"])
    assert [r["description"] for r in swedbank] == [HOLD, PURCHASE]

  async def test_tells_ingest_how_the_banks_card_holds_read_so_a_hold_stored_before_never_takes_a_purchase(self, world: World) -> None:
    """crm#2076."""
    await world.sync(bankName="Nordea")
    await world.sync(bankName="Swedbank")
    await world.sync()
    nordea, swedbank, unnamed = (ingest[3] for ingest in world.ingests)
    assert (nordea["isNotBooked"](HOLD), nordea["isNotBooked"](PURCHASE)) == (True, False)
    assert swedbank["isNotBooked"](HOLD) is False
    assert "isNotBooked" not in unnamed

  async def test_records_each_archived_page_as_a_bank_feed_arrival_and_none_for_a_page_the_archive_lost(self, world: World) -> None:
    world.upload_answers = ["doc-1", RuntimeError("storage down")]
    await world.sync(Connect(page([row()], raw_pages=['{"page":1}', '{"page":2}'])))
    assert world.arrivals == [
      {
        "company_id": "co-1",
        "user_id": "user-1",
        "document_id": "doc-1",
        "connection_id": "conn-1",
        "account_uid": "ACC003",
        "page": 1,
        "aggregator": "open_payments",
      }
    ]

  async def test_links_rows_to_the_page_they_arrived_in_and_to_nothing_when_the_archive_failed(self, world: World) -> None:
    await world.sync(Connect(page([row(raw_page_index=0)])))
    world.upload_answers = [RuntimeError("storage down")]
    await world.sync(Connect(page([row(raw_page_index=0)])))
    assert [ingest[2][0]["raw_document_id"] for ingest in world.ingests] == ["doc-1", None]
    # Those rows keep no BFL 7 kap evidence, for good: an error that reaches error tracking.
    [record] = world.errors()
    assert_has(record, msg="raw bank response page not archived", connectionId="conn-1", companyId="co-1", page=1)
    assert record["err"]["message"] == "storage down"

  async def test_a_page_the_database_refuses_leaves_the_rows_already_written(self, world: World, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    """No TS case: each upload runs in a savepoint, since here the sync shares one transaction with its rows."""

    async def refused(session: AsyncSession, *_: Any) -> dict[str, Any]:
      await session.execute(text("SELECT no_such_function()"))
      return {}

    monkeypatch.setattr(document_service, "upload_document", refused)
    assert (await world.sync())["imported"] == 1
    assert (await world.session.execute(text("SELECT count(*) FROM users WHERE id = :id"), {"id": user.id})).scalar_one() == 1

  async def test_logs_one_error_when_rows_name_no_page_of_the_response_and_none_when_every_row_names_its_page(self, world: World) -> None:
    """#87: Connect sent rows without raw_page_index, and every row was stored unlinked without a word."""
    await world.sync(Connect(page([row(), row(booking_date="2026-10-02"), row(booking_date="2026-10-03", raw_page_index=0)])))
    [record] = world.errors()
    assert "without a link to the raw bank page" in record["msg"]
    assert_has(record, connectionId="conn-1", companyId="co-1", accountUid="ACC003", rowsWithoutPage=2, rows=3, pages=1)
    # The sync itself goes on: the rows are booked, only the link is missing.
    assert len(world.ingests) == 1

    world.logged.clear()
    await world.sync(Connect(page([row(raw_page_index=0), row(booking_date="2026-10-02", raw_page_index=0)])))
    assert world.errors() == []

  async def test_keeps_a_fresh_balance_forwards_the_ingest_options_and_reports_a_truncated_or_narrowed_window(self, world: World) -> None:
    connect = Connect(page([row()], truncated=True, effective_date_from="2026-09-15"))
    stored = account(balance=5, balance_updated_at=datetime.fromtimestamp(time.time(), UTC).isoformat())
    result = await world.sync(connect, stored, options={"skipAutoCategorization": True, "rawInsertOnly": True})
    assert connect.balance_reads == []
    assert stored["balance"] == 5
    assert_has(world.ingests[0][3], skipAutoCategorization=True, rawInsertOnly=True)
    assert_has(result, truncated=True, historyNarrowed=True, effectiveFromDate="2026-09-15")

  async def test_fails_the_sync_when_rows_were_rejected_keeping_the_cursor_for_a_retry(self, world: World) -> None:
    world.ingest_answers = [{**INGESTED, "imported": 0, "errors": 1, "first_error": {"code": "PT409", "message": "route changed"}, "transaction_ids": []}]
    with pytest.raises(Exception, match="Bank transaction persistence failed: route changed") as raised:
      await world.sync()
    assert getattr(raised.value, "code", None) == "PT409"

  async def test_tells_the_caller_what_ingest_stored_before_a_check_that_fails_the_account(self, world: World) -> None:
    """Rows ingest rejected beside stored ones, and a consent that ended on the balance read: both raise after the rows are in
    the inbox, so those rows are announced."""
    stored: list[list[str]] = []
    world.ingest_answers = [{**INGESTED, "errors": 1, "first_error": {"code": "23505", "message": "duplicate"}, "transaction_ids": ["tx-9"]}]
    with pytest.raises(Exception, match="duplicate"):
      await world.sync(onStored=stored.append)
    assert stored == [["tx-9"]]
    with pytest.raises(ConsentOverError):
      await world.sync(Connect(balances=ConsentOverError("over")), onStored=stored.append)
    assert stored == [["tx-9"], ["tx-1"]]

  async def test_reports_the_rows_ingest_set_aside_as_another_currency_and_the_rest_of_the_sync_stands(self, world: World) -> None:
    """crm#1767."""
    world.ingest_answers = [{**INGESTED, "other_currency": {"USD": 1}}]
    assert_has(await world.sync(Connect(page([row(), row(currency="USD", amount=-10)]))), imported=1, errors=0, otherCurrency=1)
    assert "otherCurrency" not in await world.sync()

  async def test_lets_a_consent_that_is_over_fail_the_sync_even_from_the_balance_read_and_swallows_any_other_balance_failure(self, world: World) -> None:
    with pytest.raises(ConsentOverError):
      await world.sync(Connect(balances=ConsentOverError("over")))
    stored = account()
    assert (await world.sync(Connect(balances=RuntimeError("timeout")), stored))["imported"] == 1
    assert "balance" not in stored

  async def test_hands_back_what_the_service_says_about_the_enrichment_and_how_many_stored_rows_the_re_read_updated(self, world: World) -> None:
    connect = Connect(page([row()], enrichment={"last_enriched_at": "2026-10-12T04:05:00Z", "window_enriched": True}))
    world.ingest_answers = [{**INGESTED, "imported": 0, "duplicates": 1, "transaction_ids": [], "enriched_updated": 1}]
    result = await world.sync(connect)
    assert_has(result, duplicates=1, enrichedUpdated=1, enrichment={"lastEnrichedAt": "2026-10-12T04:05:00Z", "windowEnriched": True})
    # The request did not ask: the facts came anyway and are kept. Asking is the runner's call.
    assert "include_enrichment" not in connect.reads[0][1]
    asking = Connect()
    await world.sync(asking, includeEnrichment=True)
    assert_has(asking.reads[0][1], accountUid="ACC003", include_enrichment=True)
    assert enrichment_of({"last_enriched_at": None, "window_enriched": False}) == {"lastEnrichedAt": None, "windowEnriched": False}
    assert enrichment_of(None) is None
    # An older service (no enrichment, no counter): None and zero.
    assert_has(await world.sync(), enrichment=None, enrichedUpdated=0)

  async def test_propagates_the_typed_errors_of_the_transactions_read_untouched(self, world: World) -> None:
    with pytest.raises(ConsentOverError, match="gone"):
      await world.sync(Connect(ConsentOverError("gone")))
    assert world.ingests == []

  async def test_refuses_without_a_connector(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bank_feed_connect, "get_bank_feed_connect", lambda: None)
    with pytest.raises(RuntimeError, match="Open Payments is not configured on this installation"):
      await sync_open_payments_account(world.session, {})
