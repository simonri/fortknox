"""Port of src/lib/transactions/__tests__/ingest-not-booked-stored.test.ts (6): a stored row the feed reads as not booked
(crm#2076).

From 2026-11-20 Nordea listed card holds among its booked entries and the Enable Banking sync stored them. The sync now
leaves holds out of what it sends, so a purchase booked on the hold's day for the hold's amount arrives under the id the
hold is stored under. The feed says how it reads a hold (IngestOptions.isNotBooked), and such a stored row takes no
incoming row.
"""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.ingest_stored_world import StoredWorld
from api.transactions.external_id import build_stable_external_ids
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SCOPE = "SE0000000000000000000002"
DAY = "2026-11-20"
HOLD = "Reservation Kortköp BOKHANDELN"
PURCHASE = "Kortköp 261119 BOKHANDELN"
# The feed's reading, standing in for the Enable Banking one (is_nordea_card_hold).
FEED = {"isNotBooked": lambda text: text.startswith("Reservation ")}


def stored_id(n: int) -> str:
  return f"eb_{SCOPE}_{DAY}_-12900_{n}"


class HoldWorld(StoredWorld):
  connection_id: str

  def read(self, import_source: str = "enable_banking") -> list[dict[str, Any]]:
    """One read of the account as the sync sends it: the hold left out, ids built over the rest."""
    [external_id] = build_stable_external_ids("eb", SCOPE, [{"date": DAY, "amount": -129}])
    return [
      {
        "date": DAY,
        "value_date": DAY,
        "description": PURCHASE,
        "amount": -129,
        "currency": "SEK",
        "external_id": external_id,
        "provider_transaction_id": "pay-1",
        "bank_connection_id": self.connection_id,
        "import_source": import_source,
      }
    ]

  async def stored_hold(self, is_ignored: bool) -> None:
    """The hold as the sync stored it before it left holds out."""
    await self.seed(
      day=DAY,
      amount=-129,
      description=HOLD,
      external_id=stored_id(0),
      provider_transaction_id="hold-1",
      bank_connection_id=self.connection_id,
      import_source="enable_banking",
      is_ignored=is_ignored,
    )


@pytest_asyncio.fixture
async def db(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> HoldWorld:
  world = await HoldWorld.create(session, company, user, monkeypatch)
  world.connection_id = await world.connection()
  return world


@pytest.mark.parametrize("is_ignored", [True, False])
async def test_stores_the_purchase_booked_on_its_day_for_its_amount(db: HoldWorld, is_ignored: bool) -> None:
  await db.stored_hold(is_ignored)

  result = await db.ingest(db.read(), FEED)

  assert (result["imported"], result["duplicates"]) == (1, 0)
  assert [(row["external_id"], row["original_description"], row["is_ignored"]) for row in await db.stored()] == [
    (stored_id(0), HOLD, is_ignored),
    (stored_id(1), PURCHASE, False),
  ]


async def test_a_later_read_of_the_purchase_is_its_stored_row_not_a_third_one(db: HoldWorld) -> None:
  await db.stored_hold(True)
  await db.ingest(db.read(), FEED)

  again = await db.ingest(db.read(), FEED)

  assert (again["imported"], again["duplicates"]) == (0, 1)
  assert [(row["reason"], row["matched_external_id"]) for row in again["skipped"]] == [("external_id_match", stored_id(1))]
  assert len(await db.stored()) == 2


async def test_a_hold_the_other_feed_stored_takes_no_purchase_either_not_by_its_id_not_as_a_mirror_twin(db: HoldWorld) -> None:
  # A company moved from Enable Banking to Open Payments: both feeds key rows in one eb_ namespace, and a row of the other
  # feed counts for the cross-channel mirror, which pairs on day and amount alone.
  await db.stored_hold(True)

  result = await db.ingest(db.read("open_payments"), FEED)

  assert (result["imported"], result["duplicates"]) == (1, 0)
  purchase = await db.by_external_id(stored_id(1))
  assert (purchase["import_source"], purchase["original_description"]) == ("open_payments", PURCHASE)


async def test_a_hold_the_user_has_booked_takes_no_purchase_either(db: HoldWorld) -> None:
  await db.stored_hold(False)
  await db.book(stored_id(0))

  result = await db.ingest(db.read(), FEED)

  assert (result["imported"], result["duplicates"]) == (1, 0)
  assert (await db.by_external_id(stored_id(1)))["original_description"] == PURCHASE


async def test_the_preview_says_what_the_commit_does(db: HoldWorld) -> None:
  await db.stored_hold(True)

  preview = await db.preview(db.read(), FEED)

  assert [row["would_skip"] for row in preview] == [False]


async def test_without_the_feeds_reading_the_hold_takes_the_purchase_by_its_id_alone_as_any_stored_row_does(db: HoldWorld) -> None:
  await db.stored_hold(True)

  result = await db.ingest(db.read())

  assert (result["imported"], result["duplicates"]) == (0, 1)
  assert [(row["reason"], row["matched_external_id"]) for row in result["skipped"]] == [("external_id_match", stored_id(0))]
