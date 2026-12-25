"""Port of src/extensions/general/enable-banking/lib/__tests__/sync-stored-card-hold.test.ts (3 cases): a Nordea card hold
stored before the sync left holds out (crm#2076).

From 2026-11-20 Nordea listed card holds among its booked entries and the sync imported them; those rows are still
stored (ignored or not). The sync now leaves the holds out of the read, so a stored hold no longer takes an occurrence
index, and a purchase Nordea books on the hold's day for the hold's amount gets the id the hold is stored under. Ingest
must store that purchase, not skip it as the hold's duplicate.

The real sync feeds the real ingest pipeline over the database (the TS ran it over in-memory tables), route check
included; only the bank, the archive, the balance and ingest's collaborators (ingest_world.install) are stand-ins.
"""

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import document_service
from api.mcp import service as connect
from api.models.user import User
from api.open_banking import api_client
from api.open_banking.sync import sync_account_transactions
from api.tests.banking.conftest import insert_cash_account, insert_transaction
from api.tests.banking.eb_fakes import fake_connect_codes
from api.tests.banking.ingest_world import IngestWorld, install
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

IBAN = "SE0000000000000000000002"
DAY = "2026-11-20"
HOLD_ID = f"eb_{IBAN}_{DAY}_-12900_0"
HOLD_TEXT = "Reservation Kortköp BOKHANDELN"
PURCHASE_TEXT = "Kortköp 261119 BOKHANDELN"


def entry(entry_reference: str, remittance: str) -> dict[str, Any]:
  """One booked entry as Nordea lists it through Enable Banking."""
  return {
    "entry_reference": entry_reference,
    "status": "BOOK",
    "credit_debit_indicator": "DBIT",
    "transaction_amount": {"amount": "129.00", "currency": "SEK"},
    "booking_date": DAY,
    "value_date": DAY,
    "remittance_information": [remittance],
  }


HOLD_ENTRY = entry("2026-11-20-09.41.07.120000", HOLD_TEXT)
PURCHASE_ENTRY = entry("2026-11-20-14.05.33.481216", PURCHASE_TEXT)


class Nordea:
  """The account's cash account and connection, and the hold an earlier sync stored."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.connection = uuid4()

  async def books(self, hold_ignored: bool) -> None:
    accounts = [{"uid": "acc-1", "currency": "SEK", "iban": IBAN, "enabled": True, "ledger_account": "1930"}]
    await self.session.execute(
      text(
        """INSERT INTO bank_connections (id, user_id, company_id, bank_name, status, session_id, accounts_data)
           VALUES (:id, :u, :c, 'Nordea', 'active', 'session-1', CAST(:a AS jsonb))"""
      ),
      {"id": self.connection, "u": self.user.id, "c": self.company, "a": json.dumps(accounts)},
    )
    cash_account = await insert_cash_account(
      self.session, self.company, ledger_account="1930", iban=IBAN, external_uid="acc-1", bank_connection_id=self.connection, source="enable_banking"
    )
    await insert_transaction(
      self.session,
      self.company,
      self.user.id,
      tx_date=date.fromisoformat(DAY),
      amount=Decimal(-129),
      currency="SEK",
      external_id=HOLD_ID,
      value_date=date.fromisoformat(DAY),
      description=HOLD_TEXT,
      original_description=HOLD_TEXT,
      import_source="enable_banking",
      bank_connection_id=self.connection,
      cash_account_id=cash_account,
      provider_transaction_id=HOLD_ENTRY["entry_reference"],
      is_ignored=hold_ignored,
    )

  async def sync(self) -> dict[str, Any]:
    account = {"uid": "acc-1", "currency": "SEK", "iban": IBAN}
    return await sync_account_transactions(
      self.session, str(self.company), str(self.user.id), str(self.connection), account, "2026-11-13", DAY, None, {"bankName": "Nordea"}
    )

  async def stored(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM transactions WHERE company_id = :c ORDER BY external_id"), {"c": self.company})
    return [dict(r) for r in rows.mappings()]


@pytest.fixture
def nordea(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Nordea:
  install(IngestWorld(session, company, user), monkeypatch)
  fake_connect_codes(monkeypatch)

  async def read(*_: Any) -> dict[str, Any]:
    transactions = [HOLD_ENTRY, PURCHASE_ENTRY]
    return {"transactions": transactions, "rawPages": [json.dumps({"transactions": transactions})]}

  async def no_balance(*_: Any) -> None:
    raise RuntimeError("skip")

  async def upload(*_: Any, **__: Any) -> dict[str, Any]:
    raise RuntimeError("no archive")

  monkeypatch.setattr(connect, "bank_connector_mode", lambda company_id=None: None)
  monkeypatch.setattr(api_client, "get_all_transactions_with_raw", read)
  monkeypatch.setattr(api_client, "get_account_balance", no_balance)
  monkeypatch.setattr(document_service, "upload_document", upload)
  return Nordea(session, company, user)


class TestStoredNordeaCardHold:
  @pytest.mark.parametrize("hold_ignored", [True, False])
  async def test_stores_the_purchase_booked_on_its_day_for_its_amount(self, nordea: Nordea, hold_ignored: bool) -> None:
    await nordea.books(hold_ignored)
    result = await nordea.sync()
    assert (result["imported"], result["duplicates"], result["notBooked"]) == (1, 0, 1)
    stored = await nordea.stored()
    assert [(r["external_id"], r["original_description"], r["provider_transaction_id"]) for r in stored] == [
      (HOLD_ID, HOLD_TEXT, HOLD_ENTRY["entry_reference"]),
      (f"eb_{IBAN}_{DAY}_-12900_1", PURCHASE_TEXT, PURCHASE_ENTRY["entry_reference"]),
    ]
    # The hold is left as it was.
    assert (stored[0]["is_ignored"], stored[0]["journal_entry_id"]) == (hold_ignored, None)

  async def test_a_later_read_of_the_purchase_is_its_stored_row_and_the_hold_stays_out(self, nordea: Nordea) -> None:
    await nordea.books(True)
    await nordea.sync()
    again = await nordea.sync()
    assert (again["imported"], again["duplicates"]) == (0, 1)
    assert len(await nordea.stored()) == 2
