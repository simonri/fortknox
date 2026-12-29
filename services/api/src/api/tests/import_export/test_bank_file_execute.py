"""POST /import/bank-file/execute (port of src/app/api/import/bank-file/execute/__tests__/route.test.ts). The TS mocked
ingest, the cash account service and the sweep; here ingest and the cash accounts run on the database, `ingested` records
what the route handed ingest, and only the sweep (reconciliation's own tests cover it) and the bucket are faked."""

from collections.abc import Awaitable, Callable
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping import service as bookkeeping
from api.models.user import User
from api.reconciliation import unattended_sweep
from api.reconciliation.unattended_sweep import UnattendedSweepResult
from api.sie.bank_file import import_file
from api.sie.bank_file.parser import generate_file_hash
from api.tests.parties.conftest import anonymous, as_viewer, insert_row
from api.transactions import ingest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

URL = "/import/bank-file/execute"
HASH = "e" * 64
FEED_IBAN = "SE1280000832791234567890"
OTHER_IBAN = "SE5580000832799876543210"
# crm#1204: a Swedbank statement of the account the bank feed holds on 1931. Invented numbers.
SWEDBANK_ACCOUNT = {"iban": None, "clearing": "8327-9", "account_number": "123 456 789-0"}

type Ingested = list[dict[str, Any]]


def _body(**overrides: Any) -> dict[str, Any]:
  return {
    "transactions": [
      {"date": "2025-03-10", "description": "Hyra mars", "amount": -12000, "currency": "SEK"},
      {"date": "2025-01-05", "description": "Kundbetalning", "amount": 25000, "currency": "SEK"},
    ],
    "format": "seb",
    "filename": "kontoutdrag.csv",
    "file_hash": HASH,
    "skip_duplicates": True,
    "auto_categorize": True,
    **overrides,
  }


async def _import_row(session: AsyncSession, company: UUID) -> dict[str, Any] | None:
  found = (await session.execute(text("SELECT * FROM bank_file_imports WHERE company_id = :c"), {"c": company})).mappings().one_or_none()
  return dict(found) if found else None


async def _cash_account(session: AsyncSession, company: UUID, ledger: str) -> dict[str, Any] | None:
  found = (
    (await session.execute(text("SELECT name, currency, source FROM cash_accounts WHERE company_id = :c AND ledger_account = :l"), {"c": company, "l": ledger}))
    .mappings()
    .one_or_none()
  )
  return dict(found) if found else None


async def _stored(session: AsyncSession, company: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM transactions WHERE company_id = :c"), {"c": company})).scalar_one()


async def _nothing_written(session: AsyncSession, company: UUID, ingested: Ingested) -> bool:
  return not ingested and await _import_row(session, company) is None and await _stored(session, company) == 0


@pytest.fixture(autouse=True)
def bucket(monkeypatch: pytest.MonkeyPatch) -> dict[str, tuple[bytes, str]]:
  """The documents bucket: what parse stored, by path."""
  stored: dict[str, tuple[bytes, str]] = {}

  async def download(path: str) -> Any:
    from api.bookkeeping.document_service import StoredObject

    return StoredObject(stored[path][0], None, path, stored[path][1]) if path in stored else StoredObject(None, "Object not found")

  monkeypatch.setattr(bookkeeping, "download_documents_bucket_object", download)
  return stored


@pytest.fixture(autouse=True)
def ingested(monkeypatch: pytest.MonkeyPatch) -> Ingested:
  """Every call the route made to ingest: its rows and options (the real ingest runs)."""
  calls: Ingested = []
  real = ingest.ingest_transactions

  async def spy(session: AsyncSession, company_id: Any, user_id: Any, rows: Any, options: Any) -> Any:
    calls.append({"rows": rows, "options": options})
    return await real(session, company_id, user_id, rows, options)

  monkeypatch.setattr(ingest, "ingest_transactions", spy)
  return calls


@pytest.fixture
def ingest_answers(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
  """Give ingest's answer instead of running it."""

  def answer(**overrides: Any) -> None:
    result = {
      "imported": 2,
      "duplicates": 0,
      "reconciled": 0,
      "auto_categorized": 0,
      "auto_matched_invoices": 0,
      "errors": 0,
      "transaction_ids": [],
      **overrides,
    }

    async def fake(*args: Any) -> Any:
      return result

    monkeypatch.setattr(ingest, "ingest_transactions", fake)

  return answer


@pytest.fixture(autouse=True)
def sweeps(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  calls: list[dict[str, Any]] = []

  async def sweep(session: AsyncSession, company_id: Any, user_id: Any, **window: Any) -> UnattendedSweepResult:
    calls.append({"company_id": company_id, "user_id": user_id, **window})
    return UnattendedSweepResult(applied=1, suggested=1)

  monkeypatch.setattr(unattended_sweep, "run_unattended_reconciliation_sweep", sweep)
  return calls


async def _chart(session: AsyncSession, company: UUID, user: User, account: str, *, active: bool = True) -> None:
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (company_id, user_id, account_number, account_name, account_class, account_group, account_type, normal_balance, is_active)
      VALUES (:c, :u, :a, :a, 1, '19', 'asset', 'debit', :active)
      ON CONFLICT (company_id, account_number) DO UPDATE SET is_active = EXCLUDED.is_active
    """),
    {"c": company, "u": user.id, "a": account, "active": active},
  )


async def _sie_import(session: AsyncSession, company: UUID, user: User) -> None:
  await insert_row(
    session,
    "sie_imports",
    {
      "company_id": company,
      "user_id": user.id,
      "filename": "2025.se",
      "file_hash": "s" * 64,
      "sie_type": 4,
      "status": "completed",
      "fiscal_year_start": date(2025, 1, 1),
      "fiscal_year_end": date(2025, 12, 31),
    },
  )


@pytest.mark.asyncio
class TestSieOverlap:
  """A bank file covering a period a completed SIE import booked must not be auto-booked, and is swept against it."""

  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", URL, json=_body())).status_code == 401

  async def test_suppresses_categorization_sweeps_the_file_window_and_stamps_the_summary(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, ingested: Ingested, sweeps: list[dict[str, Any]]
  ) -> None:
    await _sie_import(session, company, user)

    response = await client.post(URL, json=_body())

    assert response.status_code == 200
    assert ingested[0]["options"]["skipAutoCategorization"] is True
    assert sweeps == [{"company_id": company, "user_id": user.id, "date_from": "2025-01-05", "date_to": "2025-03-10"}]
    row = await _import_row(session, company)
    assert row is not None
    assert {k: row["sie_sweep"][k] for k in ("auto_linked", "suggested", "date_from", "date_to")} == {
      "auto_linked": 1,
      "suggested": 1,
      "date_from": "2025-01-05",
      "date_to": "2025-03-10",
    }

  async def test_runs_no_sweep_and_keeps_categorization_without_an_overlap(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, ingested: Ingested, sweeps: list[dict[str, Any]]
  ) -> None:
    response = await client.post(URL, json=_body())

    assert response.status_code == 200
    assert "skipAutoCategorization" not in ingested[0]["options"]
    assert sweeps == []
    # Every inserted row is stamped with the import, which scopes the undo's delete.
    row = await _import_row(session, company)
    assert row is not None
    stamps = (await session.execute(text("SELECT DISTINCT bank_file_import_id FROM transactions WHERE company_id = :c"), {"c": company})).scalars().all()
    assert stamps == [row["id"]]
    assert (row["status"], row["imported_count"], row["transaction_count"], row["date_from"], row["date_to"]) == (
      "completed",
      2,
      2,
      date(2025, 1, 5),
      date(2025, 3, 10),
    )

  async def test_answers_the_duplicate_count_by_reason_without_the_row_list(self, client: httpx.AsyncClient, company: UUID) -> None:
    await client.post(URL, json=_body())

    response = await client.post(URL, json=_body())

    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["imported"], data["duplicates"]) == (0, 2)
    assert data["duplicates_by_reason"] == {"external_id_match": 2, "content_match_booked": 0, "content_match_unbooked": 0}
    assert "skipped" not in data

  async def test_never_sweeps_for_a_viewer(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, ingested: Ingested, sweeps: list[dict[str, Any]]
  ) -> None:
    await _sie_import(session, company, user)
    await as_viewer(session, company, user)

    response = await client.post(URL, json=_body())

    assert response.status_code == 200
    assert ingested[0]["options"]["rawInsertOnly"] is True
    assert sweeps == []

  async def test_never_sweeps_rows_a_viewer_got_in(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, ingest_answers: Callable[..., None], sweeps: list[dict[str, Any]]
  ) -> None:
    ingest_answers()
    await _sie_import(session, company, user)
    await as_viewer(session, company, user)

    response = await client.post(URL, json=_body())

    assert response.json()["data"]["imported"] == 2
    assert sweeps == []


@pytest.mark.asyncio
class TestSettlementAccount:
  """A picked ledger with no cash account used to be dropped silently by ingest. The route finds or creates it."""

  async def test_creates_the_cash_account_of_the_picked_ledger(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, ingested: Ingested
  ) -> None:
    await _chart(session, company, user, "1940")

    response = await client.post(URL, json=_body(settlement_account="1940"))

    assert response.status_code == 200
    assert await _cash_account(session, company, "1940") == {"name": "Bankkonto 1940", "currency": "SEK", "source": "manual"}
    assert ingested[0]["options"]["settlementAccount"] == "1940"

  async def test_denominates_a_new_cash_account_in_the_currency_most_rows_use(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, ingest_answers: Callable[..., None]
  ) -> None:
    ingest_answers()
    await _chart(session, company, user, "1932")
    rows = [
      {"date": "2025-03-10", "description": "Rent", "amount": -1200, "currency": "EUR"},
      {"date": "2025-03-11", "description": "Fee", "amount": -3, "currency": "SEK"},
      {"date": "2025-03-12", "description": "Client", "amount": 4000, "currency": "EUR"},
    ]

    response = await client.post(URL, json=_body(settlement_account="1932", transactions=rows))

    assert response.status_code == 200
    assert await _cash_account(session, company, "1932") == {"name": "Bankkonto 1932", "currency": "EUR", "source": "manual"}

  async def test_refuses_a_class_19_ledger_the_chart_does_not_have(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, ingested: Ingested
  ) -> None:
    await _chart(session, company, user, "1945", active=False)

    response = await client.post(URL, json=_body(settlement_account="1945"))

    assert response.status_code == 400
    error = response.json()["error"]
    assert (error["code"], error["details"]["account"]) == ("BANK_FILE_INVALID_SETTLEMENT_ACCOUNT", "1945")
    assert await _cash_account(session, company, "1945") is None
    assert await _nothing_written(session, company, ingested)

  async def test_touches_no_cash_account_when_the_request_names_none(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, ingested: Ingested
  ) -> None:
    before = (await session.execute(text("SELECT count(*) FROM cash_accounts WHERE company_id = :c"), {"c": company})).scalar_one()

    response = await client.post(URL, json=_body())

    assert response.status_code == 200
    assert (await session.execute(text("SELECT count(*) FROM cash_accounts WHERE company_id = :c"), {"c": company})).scalar_one() == before
    assert "settlementAccount" not in ingested[0]["options"]

  @pytest.mark.parametrize("ledger", ["2440", None])
  async def test_refuses_a_settlement_account_outside_class_19(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, ingested: Ingested, ledger: str | None
  ) -> None:
    await _chart(session, company, user, "2440")

    response = await client.post(URL, json=_body(settlement_account=ledger))

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "BANK_FILE_INVALID_SETTLEMENT_ACCOUNT"
    assert await _nothing_written(session, company, ingested)

  async def test_accepts_kassa_1910(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, ingested: Ingested) -> None:
    await _chart(session, company, user, "1910")

    response = await client.post(URL, json=_body(settlement_account="1910"))

    assert response.status_code == 200
    assert (await _cash_account(session, company, "1910") or {})["name"] == "Bankkonto 1910"
    assert ingested[0]["options"]["settlementAccount"] == "1910"

  async def test_refuses_a_cash_account_in_another_currency(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, ingested: Ingested
  ) -> None:
    await _chart(session, company, user, "1940")
    await insert_row(session, "cash_accounts", {"company_id": company, "ledger_account": "1940", "currency": "EUR", "source": "manual"})

    response = await client.post(URL, json=_body(settlement_account="1940"))

    assert response.status_code == 409
    error = response.json()["error"]
    assert (error["code"], error["details"]["account"]) == ("BANK_FILE_SETTLEMENT_ACCOUNT_UNAVAILABLE", "1940")
    assert await _nothing_written(session, company, ingested)


@pytest.mark.asyncio
class TestCompanyCard:
  # Stored sign: the wizard flipped the statement (purchases printed plus).
  ROWS = (
    {"date": "2025-03-10", "description": "Molnkontoret AB", "amount": -349, "currency": "SEK"},
    {"date": "2025-03-12", "description": "Inbetalning, tack", "amount": 12345, "currency": "SEK"},
  )

  @staticmethod
  async def _card(session: AsyncSession, company: UUID, ledger: str, currency: str) -> None:
    await insert_row(
      session, "cash_accounts", {"company_id": company, "ledger_account": ledger, "currency": currency, "source": "manual", "kind": "card", "name": "Eurocard"}
    )

  async def test_imports_to_the_cards_own_ledger(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, ingested: Ingested) -> None:
    await self._card(session, company, "2890", "SEK")

    response = await client.post(URL, json=_body(format="generic_csv", settlement_account="2890", transactions=list(self.ROWS)))

    assert response.status_code == 200
    assert (await _cash_account(session, company, "2890") or {})["name"] == "Eurocard"
    assert ingested[0]["options"]["settlementAccount"] == "2890"
    # A purchase is money out, as the preview showed it.
    assert [row["amount"] for row in ingested[0]["rows"]] == [Decimal(-349), Decimal(12345)]

  async def test_refuses_a_2890_that_is_no_card_of_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, ingested: Ingested
  ) -> None:
    await _chart(session, company, user, "2890")

    response = await client.post(URL, json=_body(settlement_account="2890", transactions=list(self.ROWS)))

    assert response.status_code == 400
    error = response.json()["error"]
    assert (error["code"], error["details"]["account"]) == ("BANK_FILE_INVALID_SETTLEMENT_ACCOUNT", "2890")
    assert await _cash_account(session, company, "2890") is None
    assert await _nothing_written(session, company, ingested)

  async def test_refuses_a_card_billed_in_another_currency(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, ingested: Ingested) -> None:
    await self._card(session, company, "2899", "EUR")

    response = await client.post(URL, json=_body(settlement_account="2899", transactions=list(self.ROWS)))

    assert response.status_code == 409
    error = response.json()["error"]
    assert (error["code"], error["details"]["reason"]) == ("BANK_FILE_SETTLEMENT_ACCOUNT_UNAVAILABLE", "currency_mismatch")
    assert await _nothing_written(session, company, ingested)

  async def test_still_refuses_2893_which_is_never_a_card(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_read(*args: Any) -> None:
      raise AssertionError("2893 is refused without reading the cards")

    monkeypatch.setattr(import_file.load_card_ledgers, "find_card_cash_account", no_read)
    assert (await client.post(URL, json=_body(settlement_account="2893", transactions=list(self.ROWS)))).status_code == 400


@pytest_asyncio.fixture
async def feed_accounts(session: AsyncSession, company: UUID, user: User) -> None:
  """The bank feed's two accounts: 1930, and the file's own on 1931."""
  connection = await insert_row(session, "bank_connections", {"company_id": company, "user_id": user.id, "bank_name": "Swedbank", "status": "active"})
  for ledger, iban in (("1930", OTHER_IBAN), ("1931", FEED_IBAN)):
    await insert_row(
      session, "cash_accounts", {"company_id": company, "ledger_account": ledger, "iban": iban, "currency": "SEK", "bank_connection_id": connection}
    )
    await _chart(session, company, user, ledger)
  await _chart(session, company, user, "1940")


@pytest.mark.usefixtures("feed_accounts")
@pytest.mark.asyncio
class TestTheFileNamesItsOwnAccount:
  async def test_refuses_another_ledger(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, ingested: Ingested) -> None:
    response = await client.post(URL, json=_body(format="swedbank", settlement_account="1930", account=SWEDBANK_ACCOUNT))

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "BANK_FILE_ACCOUNT_MISMATCH"
    assert error["details"] == {"account": "1931", "selected": "1930"}
    assert error["message"].startswith("Filen gäller bankkontot som finns på 1931, inte 1930. Importera den till 1931, så känns rader")
    assert await _nothing_written(session, company, ingested)

  @pytest.mark.parametrize("picked", [{"settlement_account": "1931"}, {}], ids=["picked", "not picked"])
  async def test_imports_onto_the_matched_ledger(self, client: httpx.AsyncClient, company: UUID, ingested: Ingested, picked: dict[str, str]) -> None:
    response = await client.post(URL, json=_body(format="swedbank", account=SWEDBANK_ACCOUNT, **picked))

    assert response.status_code == 200
    assert ingested[0]["options"]["settlementAccount"] == "1931"

  async def test_imports_a_file_of_an_unknown_account_onto_the_chosen_ledger(self, client: httpx.AsyncClient, company: UUID, ingested: Ingested) -> None:
    unknown = {"iban": None, "clearing": "8327-9", "account_number": "555 666 777-8"}

    response = await client.post(URL, json=_body(format="swedbank", settlement_account="1940", account=unknown))

    assert response.status_code == 200
    assert ingested[0]["options"]["settlementAccount"] == "1940"

  async def test_answers_400_for_a_malformed_account(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, ingested: Ingested) -> None:
    response = await client.post(URL, json=_body(settlement_account="1930", account={"iban": 42}))

    assert response.status_code == 400
    error = response.json()["error"]
    assert (error["code"], error["details"]["field"]) == ("VALIDATION_ERROR", "account")
    assert await _nothing_written(session, company, ingested)

  async def test_answers_500_when_the_cash_accounts_cannot_be_read(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, ingested: Ingested
  ) -> None:
    await session.execute(text("ALTER TABLE cash_accounts RENAME COLUMN iban TO iban_gone"))

    response = await client.post(URL, json=_body(settlement_account="1930", account=SWEDBANK_ACCOUNT))

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "BANK_FILE_EXECUTE_FAILED"
    assert await _nothing_written(session, company, ingested)


@pytest.mark.asyncio
async def test_hands_ingest_every_field_the_parser_read(client: httpx.AsyncClient, company: UUID, ingested: Ingested) -> None:
  row = {
    "date": "2025-03-10",
    "description": "Faktura 1001",
    "amount": 12500,
    "currency": "SEK",
    "reference": "1001000000017",
    "counterparty": "Kund AB",
    "raw_line": "ACSR-1",
    "value_date": "2025-03-11",
    "end_to_end_id": "E2E-1",
    "provider_transaction_id": "ACSR-1",
    "counterparty_iban": "SE4550000000058398257466",
    "bank_transaction_code": "PMNT-RCDT-DMCT",
    "balance": 98765.43,
  }

  response = await client.post(URL, json=_body(transactions=[row], format="camt053"))

  assert response.status_code == 200
  assert ingested[0]["rows"] == [
    {
      "external_id": "camt053_ACSR-1",
      "date": "2025-03-10",
      "description": "Faktura 1001",
      "amount": Decimal(12500),
      "currency": "SEK",
      "reference": "1001000000017",
      "merchant_name": "Kund AB",
      "import_source": "camt053",
      "value_date": "2025-03-11",
      "end_to_end_id": "E2E-1",
      "provider_transaction_id": "ACSR-1",
      "counterparty_iban": "SE4550000000058398257466",
      "bank_transaction_code": "PMNT-RCDT-DMCT",
      "balance_after": Decimal("98765.43"),
    }
  ]


@pytest.mark.asyncio
class TestArrival:
  """Recorded once the rows entered, pointing at the original the parse step archived under the file's hash."""

  @staticmethod
  async def _arrivals(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
    return [dict(r) for r in (await session.execute(text("SELECT * FROM arrivals WHERE company_id = :c"), {"c": company})).mappings()]

  async def test_records_a_bank_file_arrival_pointing_at_the_original(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, bucket: dict[str, tuple[bytes, str]]
  ) -> None:
    path = f"documents/{company}/arrivals/bank_file/{HASH}/kontoutdrag.csv"
    bucket[path] = (b"statement", "text/csv")

    response = await client.post(URL, json=_body())

    assert response.status_code == 200
    import_id = response.json()["data"]["import_id"]
    [arrival] = await self._arrivals(session, company)
    assert {k: arrival[k] for k in ("source", "source_ref", "fetched_by", "original_path", "original_size", "original_mime")} == {
      "source": "bank_file",
      "source_ref": import_id,
      "fetched_by": {"type": "user", "user_id": str(user.id)},
      "original_path": path,
      "original_size": 9,
      "original_mime": "text/csv",
    }
    assert arrival["source_meta"] == {
      "via": "app",
      "bank_file_import_id": import_id,
      "filename": "kontoutdrag.csv",
      "file_hash": HASH,
      "format": "seb",
      "transaction_count": 2,
      "imported_count": 2,
      "date_from": "2025-01-05",
      "date_to": "2025-03-10",
    }

  async def test_records_no_arrival_when_every_row_failed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, ingest_answers: Callable[..., None]
  ) -> None:
    ingest_answers(imported=0, errors=2)

    response = await client.post(URL, json=_body())

    assert response.status_code == 200
    row = await _import_row(session, company)
    assert row is not None
    assert (row["status"], row["imported_count"], row["error_message"]) == ("failed", 0, "2 transactions failed to import")
    assert await self._arrivals(session, company) == []

  async def test_answers_the_import_when_the_arrival_cannot_be_recorded(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def down(path: str) -> Awaitable[Any]:
      raise OSError("storage down")

    monkeypatch.setattr(bookkeeping, "download_documents_bucket_object", down)

    response = await client.post(URL, json=_body())

    assert response.status_code == 200
    assert await self._arrivals(session, company) == []


@pytest.mark.asyncio
async def test_answers_400_without_transactions(client: httpx.AsyncClient, company: UUID) -> None:
  response = await client.post(URL, json=_body(transactions=[]))
  assert response.status_code == 400
  assert response.json()["error"]["code"] == "BANK_FILE_NO_TRANSACTIONS"


@pytest.mark.asyncio
@pytest.mark.parametrize("absent", ["description", "date", "amount"])
async def test_a_row_without_a_field_costs_at_most_that_row(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, ingested: Ingested, absent: str
) -> None:
  """The route checks no row: a missing description becomes the placeholder title, and the database refuses a row without
  a date or an amount, while the file's other rows are imported."""
  body = _body()
  del body["transactions"][1][absent]
  response = await client.post(URL, json=body)
  assert response.status_code == 200, response.text
  refused = int(absent != "description")
  assert (response.json()["data"]["imported"], response.json()["data"]["errors"]) == (2 - refused, refused)
  assert await _stored(session, company) == 2 - refused
  row = await _import_row(session, company)
  assert row is not None
  assert (row["status"], row["imported_count"]) == ("completed", 2 - refused)
  assert row["date_to"] == (None if absent == "date" else date(2025, 3, 10))
  hashed = {"date": "2025-01-05", "description": "Kundbetalning", "amount": "25000", absent: "undefined"}
  composite = f"seb|{hashed['date']}|{hashed['description']}|{hashed['amount']}|1"
  assert ingested[0]["rows"][1]["external_id"] == f"seb_{generate_file_hash(composite)[:16]}"
