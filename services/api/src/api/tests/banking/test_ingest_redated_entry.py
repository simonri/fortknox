"""Port of src/lib/transactions/__tests__/ingest-redated-entry.test.ts (3): a bank entry the bank re-dates between two
reads (crm#2024).

The bank-feed key carries the booking date ({scope}_{date}_{öre}_{n}), so an entry the bank dates one day later on a later
read got a new key and landed in the inbox a second time, next to the row the user had already booked. The bank's own id
(provider_transaction_id) is the same on both reads; ingest pairs the re-read with its stored row by that id.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.ingest_stored_world import StoredWorld
from api.transactions.external_id import build_stable_external_ids
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SCOPE = "SE0000000000000000000001"

type Entry = tuple[str, str, float, str, float]
"""The bank's id, the date, the amount, the description, the balance after."""


def fee(bank_id: str, day: str, balance_after: float) -> Entry:
  return (bank_id, day, -0.99, "Fee", balance_after)


# The observed shape, with made-up amounts: a payment and its fee booked on the 15th on the first read, the same two
# entries (same ids, same balance after) on the 16th on a later one, beside fees that kept their day and a new fee.
FIRST_READ: list[Entry] = [
  fee("fee-1", "2026-11-15", 8749),
  ("pay-1", "2026-11-15", -1250, "Överföring", 8750),
  fee("fee-2", "2026-11-15", 10000.99),
  fee("fee-3", "2026-11-15", 10001.98),
]
LATER_READ: list[Entry] = [
  fee("fee-4", "2026-11-16", 8748.01),
  fee("fee-1", "2026-11-16", 8749),
  ("pay-1", "2026-11-16", -1250, "Överföring", 8750),
  fee("fee-2", "2026-11-15", 10000.99),
  fee("fee-3", "2026-11-15", 10001.98),
]


@pytest_asyncio.fixture
async def db(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> StoredWorld:
  return await StoredWorld.create(session, company, user, monkeypatch)


@pytest_asyncio.fixture
async def connection(db: StoredWorld) -> str:
  return await db.connection()


def read(connection: str, entries: list[Entry]) -> list[dict[str, Any]]:
  """One read of the account as the Open Payments sync maps it (lib/bank-feed/sync.ts)."""
  ids = build_stable_external_ids("eb", SCOPE, [{"date": day, "amount": amount} for _, day, amount, _, _ in entries])
  return [
    {
      "date": day,
      "value_date": day,
      "description": description,
      "amount": amount,
      "currency": "SEK",
      "external_id": external_id,
      "provider_transaction_id": bank_id,
      "balance_after": balance_after,
      "bank_connection_id": connection,
      "import_source": "open_payments",
    }
    for external_id, (bank_id, day, amount, description, balance_after) in zip(ids, entries, strict=True)
  ]


async def test_skips_the_re_dated_entries_as_the_rows_already_stored_booked_or_not_and_imports_only_the_new_fee(db: StoredWorld, connection: str) -> None:
  assert (await db.ingest(read(connection, FIRST_READ)))["imported"] == 4
  fee_1, pay_1 = (await db.stored())[:2]
  await db.book(fee_1["external_id"], pay_1["external_id"])
  booked = {row["provider_transaction_id"]: row["journal_entry_id"] for row in await db.stored()}

  result = await db.ingest(read(connection, LATER_READ))

  assert result["imported"] == 1
  assert result["duplicates"] == 4
  assert result["duplicates_by_reason"]["external_id_match"] == 4
  stored = await db.stored()
  assert sorted(row["provider_transaction_id"] for row in stored) == ["fee-1", "fee-2", "fee-3", "fee-4", "pay-1"]
  by_bank_id = {row["provider_transaction_id"]: row for row in stored}
  # The stored rows keep their day and their verifikat.
  for bank_id in ("pay-1", "fee-1"):
    assert by_bank_id[bank_id]["date"].isoformat() == "2026-11-15"
    assert booked[bank_id] is not None
    assert by_bank_id[bank_id]["journal_entry_id"] == booked[bank_id]
  # Each re-read wrote to its own stored row: every fee keeps its own balance.
  assert by_bank_id["fee-2"]["balance_after"] == Decimal("10000.99")
  assert by_bank_id["fee-3"]["balance_after"] == Decimal("10001.98")


async def test_the_preview_says_what_the_commit_does(db: StoredWorld, connection: str) -> None:
  await db.ingest(read(connection, FIRST_READ))
  before = await db.snapshot()

  preview = await db.preview(read(connection, LATER_READ))

  assert [row["would_skip"] for row in preview] == [False, True, True, True, True]
  assert await db.snapshot() == before


async def test_keeps_a_real_second_payment_with_its_own_bank_id_on_the_next_day(db: StoredWorld, connection: str) -> None:
  await db.ingest(read(connection, FIRST_READ))

  result = await db.ingest(read(connection, [("pay-2", "2026-11-16", -1250, "Överföring", 7500), *FIRST_READ]))

  assert result["imported"] == 1
  assert len([row for row in await db.stored() if row["amount"] == -1250]) == 2
