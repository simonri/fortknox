"""Port of src/lib/transactions/__tests__/ingest-identical-rows.test.ts (27): identical bank rows on one day, which are
copies and which are movements.

A bank can book several identical movements on one day (the same fee, amount and text), each with its own bank
reference. The content bridge exists to skip re-imports; it must never take one of those for a copy of another (GitHub
3496). Pinned, in order: rows of one call never dedup against each other, and a feed that states its ids are bank
references never loses a new id to a stored row of the same feed; the protection against real duplicates survives; the
preview and the commit agree row by row, and every skipped row is named with its reason.
"""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.ingest_stored_world import StoredWorld
from api.tests.banking.ingest_world import statements
from api.transactions.external_id import build_stable_external_ids
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DAY = "2025-03-10"
# A feed that keys every row on the bank's own booking reference.
FEED = "bank_api_feed"
CSV = "csv_testbank"
FEE = {"date": DAY, "description": "Transaktionsavgift", "amount": -12.5, "currency": "SEK"}
STORED_FEE: dict[str, Any] = {"day": DAY, "description": "Transaktionsavgift", "amount": -12.5}
STABLE = {"stableExternalIds": True}
IBAN = "SE0000000000000000000001"
OTHER_IBAN = "SE0000000000000000000002"


@pytest_asyncio.fixture
async def db(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> StoredWorld:
  return await StoredWorld.create(session, company, user, monkeypatch)


def feed_fee(external_id: str, **overrides: Any) -> dict[str, Any]:
  return {**FEE, "external_id": external_id, "import_source": FEED, **overrides}


def csv_fee(external_id: str, **overrides: Any) -> dict[str, Any]:
  return feed_fee(external_id, **{"import_source": CSV, **overrides})


def by_reason(external_id: int = 0, booked: int = 0, unbooked: int = 0) -> dict[str, int]:
  return {"external_id_match": external_id, "content_match_booked": booked, "content_match_unbooked": unbooked}


class TestIdenticalRowsThatAreSeparateMovements:
  async def test_imports_every_identical_row_that_arrives_in_one_call(self, db: StoredWorld) -> None:
    result = await db.ingest([feed_fee("ref-1"), feed_fee("ref-2"), feed_fee("ref-3")])

    assert result["imported"] == 3
    assert result["duplicates"] == 0
    assert result["skipped"] == []
    assert await db.external_ids() == ["ref-1", "ref-2", "ref-3"]

  async def test_imports_a_third_fee_with_its_own_bank_reference_when_the_two_stored_twins_are_booked(self, db: StoredWorld) -> None:
    await db.ingest([feed_fee("ref-1"), feed_fee("ref-2")], STABLE)
    await db.book("ref-1", "ref-2")

    result = await db.ingest([feed_fee("ref-3")], STABLE)

    assert result["imported"] == 1
    assert result["duplicates"] == 0
    assert result["skipped"] == []
    assert await db.external_ids() == ["ref-1", "ref-2", "ref-3"]

  async def test_imports_a_third_fee_with_its_own_bank_reference_when_the_two_stored_twins_are_unbooked(self, db: StoredWorld) -> None:
    await db.ingest([feed_fee("ref-1"), feed_fee("ref-2")], STABLE)

    result = await db.ingest([feed_fee("ref-3")], STABLE)

    assert result["imported"] == 1
    assert result["skipped"] == []
    assert await db.external_ids() == ["ref-1", "ref-2", "ref-3"]

  async def test_still_recognises_a_re_delivered_booking_by_its_id_and_imports_only_the_new_one(self, db: StoredWorld) -> None:
    await db.ingest([feed_fee("ref-1"), feed_fee("ref-2")], STABLE)
    await db.book("ref-1")

    # The bank re-sends the whole day: two known references, one new.
    result = await db.ingest([feed_fee("ref-1"), feed_fee("ref-2"), feed_fee("ref-3")], STABLE)

    assert result["imported"] == 1
    assert result["duplicates_by_reason"] == by_reason(external_id=2)
    assert [(row["external_id"], row["reason"]) for row in result["skipped"]] == [("ref-1", "external_id_match"), ("ref-2", "external_id_match")]
    assert len(await db.stored()) == 3

  async def test_never_re_keys_a_bank_reference_even_one_shaped_like_a_content_derived_id(self, db: StoredWorld) -> None:
    # "<scope>_<date>_<öre>_<n>" is the shape of the occurrence-index ids that get re-keyed against stored rows by
    # description. A bank reference that happens to look like one is still an identity.
    await db.ingest([feed_fee(f"acct_{DAY}_-1250_0")], STABLE)

    result = await db.ingest([feed_fee(f"acct_{DAY}_-1250_1")], STABLE)

    assert result["imported"] == 1
    assert await db.external_ids() == [f"acct_{DAY}_-1250_0", f"acct_{DAY}_-1250_1"]

  async def test_imports_the_daily_fee_of_the_next_day_under_its_own_bank_reference(self, db: StoredWorld) -> None:
    await db.ingest([feed_fee("ref-1")], STABLE)

    # The batch spans both days, so yesterday's stored fee is in view.
    result = await db.ingest([feed_fee("ref-other", description="Annat köp", amount=-77), feed_fee("ref-2", date="2025-03-11")], STABLE)

    assert result["imported"] == 2


class TestAFeedThatHasNotSaidItsIdsAreBankReferences:
  """Without the statement a later identical row is still absorbed, but never silently: the control for the cases above."""

  async def test_absorbs_a_later_identical_row_into_a_booked_twin_and_names_it_in_the_result(self, db: StoredWorld) -> None:
    await db.ingest([feed_fee("ref-1"), feed_fee("ref-2")])
    await db.book("ref-1", "ref-2")

    result = await db.ingest([feed_fee("ref-3")])

    assert result["imported"] == 0
    assert result["duplicates"] == 1
    assert result["duplicates_by_reason"] == by_reason(booked=1)
    assert result["skipped"] == [
      {
        "external_id": "ref-3",
        "reason": "content_match_booked",
        "matched_external_id": "ref-1",
        "matched_transaction_id": (await db.by_external_id("ref-1"))["id"],
      }
    ]
    assert len(await db.stored()) == 2

  async def test_absorbs_a_later_identical_row_into_an_unbooked_twin_and_names_it_in_the_result(self, db: StoredWorld) -> None:
    await db.ingest([feed_fee("ref-1"), feed_fee("ref-2")])

    result = await db.ingest([feed_fee("ref-3")])

    assert result["imported"] == 0
    assert result["skipped"] == [
      {
        "external_id": "ref-3",
        "reason": "content_match_unbooked",
        "matched_external_id": "ref-1",
        "matched_transaction_id": (await db.by_external_id("ref-1"))["id"],
      }
    ]

  async def test_does_nothing_with_the_statement_when_the_rows_carry_no_feed_label(self, db: StoredWorld) -> None:
    await db.ingest([feed_fee("ref-1", import_source=None)], STABLE)
    await db.book("ref-1")

    result = await db.ingest([feed_fee("ref-2", import_source=None)], STABLE)

    assert result["imported"] == 0
    assert (result["skipped"][0]["external_id"], result["skipped"][0]["reason"]) == ("ref-2", "content_match_booked")


class TestReImportsAreStillSkipped:
  async def test_skips_the_same_statement_imported_twice_also_when_the_rows_moved_and_every_id_is_new(self, db: StoredWorld) -> None:
    # File ids are hashes of the row position: a wider export of the same period gives the same three fees new ids.
    await db.ingest([csv_fee("csv-a1"), csv_fee("csv-a2"), csv_fee("csv-a3")])

    again = await db.ingest([csv_fee("csv-b1"), csv_fee("csv-b2"), csv_fee("csv-b3")])

    assert again["imported"] == 0
    assert again["duplicates_by_reason"]["content_match_unbooked"] == 3
    assert len(await db.stored()) == 3

  async def test_counts_a_later_statement_with_one_more_identical_row_imports_exactly_that_one(self, db: StoredWorld) -> None:
    await db.ingest([csv_fee("csv-a1"), csv_fee("csv-a2")])

    later = await db.ingest([csv_fee("csv-b1"), csv_fee("csv-b2"), csv_fee("csv-b3")])

    assert later["imported"] == 1
    assert later["duplicates"] == 2
    assert len(await db.stored()) == 3

  async def test_skips_the_feed_after_a_bank_file_of_the_same_period_although_the_feed_states_stable_ids(self, db: StoredWorld) -> None:
    await db.ingest([csv_fee("csv-1"), csv_fee("csv-2")])
    await db.book("csv-1")

    # Another channel named these rows: the ids say nothing about them.
    feed = await db.ingest([feed_fee("ref-1"), feed_fee("ref-2")], STABLE)

    assert feed["imported"] == 0
    assert feed["duplicates_by_reason"] == by_reason(booked=1, unbooked=1)
    assert len(await db.stored()) == 2

  async def test_skips_the_feed_after_a_bank_file_when_the_two_channels_word_the_row_differently(self, db: StoredWorld) -> None:
    await db.ingest([csv_fee("csv-1", description="BANKEN AB"), csv_fee("csv-2", description="BANKEN AB")])

    feed = await db.ingest([feed_fee("ref-1"), feed_fee("ref-2")], STABLE)

    assert feed["imported"] == 0
    assert len(await db.stored()) == 2

  async def test_skips_a_feed_whose_provider_regenerated_its_ids(self, db: StoredWorld) -> None:
    # No statement: the ids are not identities.
    await db.ingest([feed_fee("old-1"), feed_fee("old-2"), feed_fee("old-3", description="Hyra mars", amount=-9000)])
    await db.book("old-1")

    resync = await db.ingest([feed_fee("new-1"), feed_fee("new-2"), feed_fee("new-3", description="Hyra mars", amount=-9000)])

    assert resync["imported"] == 0
    assert resync["duplicates"] == 3
    assert len(await db.stored()) == 3

  async def test_skips_a_reconnected_feed_that_minted_new_ids_although_it_states_stable_ids(self, db: StoredWorld) -> None:
    # "The same feed" is the label AND the bank connection, so the statement only has to hold within one connection:
    # across a reconnect the rows dedup on content again.
    old, new = await db.connection(), await db.connection()
    await db.ingest([feed_fee("old-1", bank_connection_id=old), feed_fee("old-2", bank_connection_id=old)], STABLE)
    await db.book("old-1")

    reconnected = await db.ingest([feed_fee("new-1", bank_connection_id=new), feed_fee("new-2", bank_connection_id=new)], STABLE)

    assert reconnected["imported"] == 0
    assert reconnected["duplicates"] == 2
    assert len(await db.stored()) == 2

    # Within the new connection the ids are identities again.
    on_new = {"bank_connection_id": new, "date": "2025-03-11"}
    await db.ingest([feed_fee("new-3", **on_new), feed_fee("new-4", **on_new)], STABLE)
    later = await db.ingest([feed_fee("new-5", **on_new)], STABLE)
    assert later["imported"] == 1
    assert len(await db.stored()) == 5

  async def test_skips_the_re_delivery_after_the_old_connection_was_deleted(self, session: AsyncSession, db: StoredWorld) -> None:
    old, new = await db.connection(), await db.connection()
    await db.ingest([feed_fee("old-1", bank_connection_id=old), feed_fee("old-2", bank_connection_id=old)], STABLE)
    # transactions.bank_connection_id is ON DELETE SET NULL.
    await session.execute(text("DELETE FROM bank_connections WHERE id = :id"), {"id": old})
    assert [row["bank_connection_id"] for row in await db.stored()] == [None, None]

    reconnected = await db.ingest([feed_fee("new-1", bank_connection_id=new), feed_fee("new-2", bank_connection_id=new)], STABLE)

    assert reconnected["imported"] == 0
    assert len(await db.stored()) == 2

  async def test_lets_a_stored_row_of_the_same_feed_without_an_id_absorb_an_incoming_row(self, db: StoredWorld) -> None:
    # Nothing says it is another booking.
    await db.seed(**STORED_FEE, import_source=FEED, external_id=None)

    result = await db.ingest([feed_fee("ref-1")], STABLE)

    assert result["imported"] == 0
    assert result["skipped"] == [
      {
        "external_id": "ref-1",
        "reason": "content_match_unbooked",
        "matched_external_id": None,
        "matched_transaction_id": (await db.stored())[0]["id"],
      }
    ]


class TestKnownLimitTwinsThatCameThroughAnotherChannel:
  """A bank file stored two fees. The feed's copies of those two were absorbed by them and, being skipped, left no trace.
  A third fee then arrives alone: nothing stored says the file's two rows are already spoken for, so one of them absorbs
  it. Closing this needs the absorbed id to be remembered on the stored row; until then the row is at least named."""

  async def test_absorbs_a_new_stable_id_row_that_arrives_alone_and_names_it(self, db: StoredWorld) -> None:
    await db.ingest([csv_fee("csv-1"), csv_fee("csv-2")])
    await db.ingest([feed_fee("ref-1"), feed_fee("ref-2")], STABLE)  # both absorbed

    third = await db.ingest([feed_fee("ref-3")], STABLE)

    assert third["imported"] == 0
    assert third["skipped"] == [
      {
        "external_id": "ref-3",
        "reason": "content_match_unbooked",
        "matched_external_id": "csv-1",
        "matched_transaction_id": (await db.by_external_id("csv-1"))["id"],
      }
    ]

  async def test_imports_the_third_when_the_feed_delivers_all_three_together(self, db: StoredWorld) -> None:
    await db.ingest([csv_fee("csv-1"), csv_fee("csv-2")])

    all_three = await db.ingest([feed_fee("ref-1"), feed_fee("ref-2"), feed_fee("ref-3")], STABLE)

    assert all_three["imported"] == 1
    assert all_three["duplicates"] == 2


OLD_PROVIDER = "enable_banking"
NEW_PROVIDER = "new_bank_feed"
SWITCH_OPTIONS = {"settlementAccount": "1930", "stableExternalIds": True}


def old_id(day: str, amount: float, n: int) -> str:
  """The old provider's ids, in their stored format: scope, date, öre, occurrence."""
  return build_stable_external_ids("eb", IBAN, [{"date": day, "amount": amount}] * (n + 1))[n]


class TestSwitchingTheBankFeedToAnotherProvider:
  """Every company's feed ids change once."""

  @pytest_asyncio.fixture
  async def new_connection(self, db: StoredWorld) -> str:
    return await db.connection()

  @pytest_asyncio.fixture
  async def old_feed(self, db: StoredWorld) -> None:
    """What the old provider left behind: a few days of rows, some booked."""
    account = await db.cash("1930", IBAN)
    connection = await db.connection()
    for n, day, description, amount in (
      (0, DAY, "Transaktionsavgift", -12.5),
      (1, DAY, "Transaktionsavgift", -12.5),
      (0, DAY, "Hyra mars Fastighets AB", -9000),
      (0, "2025-03-11", "Kund AB faktura 1042", 25000),
      (0, "2025-03-12", "Kortköp MATBUTIK", -349.5),
    ):
      await db.seed(
        day=day,
        description=description,
        amount=amount,
        import_source=OLD_PROVIDER,
        external_id=old_id(day, amount, n),
        cash_account_id=account,
        bank_connection_id=connection,
      )
    await db.book(old_id(DAY, -12.5, 0), old_id(DAY, -9000, 0))

  @staticmethod
  def fee(external_id: str, connection: str) -> dict[str, Any]:
    return {**FEE, "external_id": external_id, "import_source": NEW_PROVIDER, "bank_connection_id": connection}

  def new_feed_rows(self, connection: str) -> list[dict[str, Any]]:
    """The same month as the new provider reports it: new ids, same bookings."""
    return [
      self.fee("np-fee-1", connection),
      self.fee("np-fee-2", connection),
      {**self.fee("np-rent", connection), "description": "Hyra mars Fastighets AB", "amount": -9000},
      {**self.fee("np-invoice", connection), "date": "2025-03-11", "description": "Kund AB faktura 1042", "amount": 25000},
      {**self.fee("np-card", connection), "date": "2025-03-12", "description": "Kortköp MATBUTIK", "amount": -349.5},
    ]

  @pytest.mark.usefixtures("old_feed")
  async def test_imports_nothing_when_the_new_provider_re_delivers_what_the_old_one_stored_although_it_states_stable_ids(
    self, db: StoredWorld, new_connection: str
  ) -> None:
    first = await db.ingest(self.new_feed_rows(new_connection), SWITCH_OPTIONS)

    assert first["imported"] == 0
    assert first["duplicates"] == 5
    assert first["duplicates_by_reason"] == by_reason(booked=2, unbooked=3)
    assert len(await db.stored()) == 5

    # And the night after: the same window again, still nothing new.
    second = await db.ingest(self.new_feed_rows(new_connection), SWITCH_OPTIONS)

    assert second["imported"] == 0
    assert len(await db.stored()) == 5

  @pytest.mark.usefixtures("old_feed")
  async def test_imports_nothing_when_the_new_adapter_reuses_the_old_label_on_a_new_connection(self, db: StoredWorld, new_connection: str) -> None:
    relabelled = [{**row, "import_source": OLD_PROVIDER} for row in self.new_feed_rows(new_connection)]

    first = await db.ingest(relabelled, SWITCH_OPTIONS)

    assert first["imported"] == 0
    assert first["duplicates"] == 5
    assert len(await db.stored()) == 5

  @pytest.mark.usefixtures("old_feed")
  async def test_imports_nothing_when_the_new_provider_makes_no_statement_about_its_ids(self, db: StoredWorld, new_connection: str) -> None:
    first = await db.ingest(self.new_feed_rows(new_connection), {"settlementAccount": "1930"})

    assert first["imported"] == 0
    assert len(await db.stored()) == 5

  @pytest.mark.usefixtures("old_feed")
  async def test_imports_exactly_the_one_movement_the_old_provider_never_delivered(self, db: StoredWorld, new_connection: str) -> None:
    rows = [*self.new_feed_rows(new_connection), self.fee("np-fee-3", new_connection)]

    first = await db.ingest(rows, SWITCH_OPTIONS)

    assert first["imported"] == 1
    assert first["duplicates"] == 5
    assert len(await db.stored()) == 6

    # Re-delivered the next night: the stored new-provider row is an id match, the other two fees still find the old
    # provider's two rows.
    second = await db.ingest(rows, SWITCH_OPTIONS)

    assert second["imported"] == 0
    assert second["duplicates_by_reason"]["external_id_match"] == 1
    assert len(await db.stored()) == 6

  async def test_imports_a_new_booking_after_the_switch_although_identical_rows_of_the_new_provider_are_stored(
    self, db: StoredWorld, new_connection: str
  ) -> None:
    await db.cash("1930", IBAN)
    await db.ingest([self.fee("np-fee-1", new_connection), self.fee("np-fee-2", new_connection)], SWITCH_OPTIONS)
    await db.book("np-fee-1", "np-fee-2")

    result = await db.ingest([self.fee("np-fee-3", new_connection)], SWITCH_OPTIONS)

    assert result["imported"] == 1
    assert len(await db.stored()) == 3


def mixed_batch() -> list[dict[str, Any]]:
  return [
    feed_fee("ref-2"),  # stored under this id
    feed_fee("ref-3"),  # new reference, identical to two stored rows of this feed
    feed_fee("ref-rent", description="Hyra mars Fastighets AB", amount=-9000),  # bridges a booked file row
    feed_fee("ref-payee", date="2025-03-11", description="OCR 55512", amount=-700),  # mirrors a file row
    feed_fee("ref-deposit", date="2025-03-12", description="Insättning 4411", amount=5000),  # mirrors a hand booking
    feed_fee("ref-sek", date="2025-03-13", description="Leverantör X", amount=-250),  # EUR twin: not the same
    feed_fee("ref-1930", date="2025-03-14", description="Leverantör Y", amount=-480),  # twin on another account
    feed_fee("ref-new", date="2025-03-15", description="Nytt köp", amount=-99),  # nothing like it stored
  ]


class TestTheDryRunAndTheCommitAgree:
  @pytest_asyncio.fixture
  async def mixed(self, db: StoredWorld) -> None:
    """Stored state that exercises every path of the decision."""
    on_1930 = {"cash_account_id": await db.cash("1930", IBAN)}
    on_1940 = {"cash_account_id": await db.cash("1940", OTHER_IBAN)}
    # The feed's own earlier rows: one booked, one not.
    await db.seed(**STORED_FEE, import_source=FEED, external_id="ref-1", booked=True, **on_1930)
    await db.seed(**STORED_FEE, import_source=FEED, external_id="ref-2", **on_1930)
    # A bank file's rows: one that bridges by text, one that only mirrors.
    await db.seed(day=DAY, description="Hyra mars", amount=-9000, import_source=CSV, external_id="csv-rent", booked=True, **on_1930)
    await db.seed(day="2025-03-11", description="BOLAGET AB", amount=-700, import_source=CSV, external_id="csv-payee", **on_1930)
    # A movement the user booked by hand before the feed delivered it.
    await db.seed(day="2025-03-12", description="Egen insättning", amount=5000, import_source="mcp", external_id=None, deposit_on="1930")
    # Same day, amount and text, but another currency and another account.
    await db.seed(day="2025-03-13", description="Leverantör X", amount=-250, currency="EUR", import_source=CSV, external_id="csv-eur", **on_1930)
    await db.seed(day="2025-03-14", description="Leverantör Y", amount=-480, import_source=CSV, external_id="csv-other-account", **on_1940)

  @pytest.mark.usefixtures("mixed")
  @pytest.mark.parametrize(
    ("options", "expected_imports"),
    [
      pytest.param({"settlementAccount": "1930", "stableExternalIds": True}, ["ref-3", "ref-sek", "ref-1930", "ref-new"], id="the feed states stable ids"),
      pytest.param({"settlementAccount": "1930"}, ["ref-sek", "ref-1930", "ref-new"], id="the feed makes no statement"),
      pytest.param({"stableExternalIds": True}, ["ref-3", "ref-sek", "ref-new"], id="no settlement account is given"),
    ],
  )
  async def test_row_by_row(self, session: AsyncSession, db: StoredWorld, options: dict[str, Any], expected_imports: list[str]) -> None:
    before = await db.snapshot()

    async with statements(session) as sent:
      preview = await db.preview(mixed_batch(), options)

    # The preview is read-only.
    assert sent
    assert [s for s in sent if not s.lstrip().upper().startswith(("SELECT", "SAVEPOINT", "RELEASE"))] == []
    assert await db.snapshot() == before

    result = await db.ingest(mixed_batch(), options)

    # Every row the preview said would be imported was inserted, and no other.
    would_import = [row["external_id"] for row in preview if not row["would_skip"]]
    inserted = [row["external_id"] for row in await db.stored() if row["id"] in result["transaction_ids"]]
    assert would_import == expected_imports
    assert inserted == would_import
    assert result["imported"] == len(would_import)
    assert result["errors"] == 0
    # The hand-booked row is bound to the batch's account, when it has one.
    [hand_booked] = [row for row in await db.stored() if row["import_source"] == "mcp"]
    assert (hand_booked["cash_account_id"] is not None) == ("settlementAccount" in options)

    # Every row the preview said would be skipped was skipped, for the same reason, against the same stored row.
    would_skip = [
      {
        "external_id": row["external_id"],
        "reason": row["skip_reason"],
        "matched_external_id": row["matched_external_id"],
        "matched_transaction_id": row["matched_transaction_id"],
      }
      for row in preview
      if row["would_skip"]
    ]
    assert result["skipped"] == would_skip
    assert result["duplicates"] == len(would_skip)

    # Nothing is unaccounted for: imported + skipped = sent.
    assert result["imported"] + result["duplicates"] == len(mixed_batch())

  @pytest.mark.usefixtures("mixed")
  async def test_names_every_reason_once_in_the_mixed_batch(self, db: StoredWorld) -> None:
    preview = await db.preview(mixed_batch(), {"settlementAccount": "1930", "stableExternalIds": True})

    assert [(row["external_id"], row["skip_reason"], row["matched_external_id"]) for row in preview] == [
      ("ref-2", "external_id_match", "ref-2"),
      ("ref-3", None, None),
      ("ref-rent", "content_match_booked", "csv-rent"),
      ("ref-payee", "content_match_unbooked", "csv-payee"),
      ("ref-deposit", "content_match_booked", None),
      ("ref-sek", None, None),
      ("ref-1930", None, None),
      ("ref-new", None, None),
    ]

  async def test_returns_an_empty_preview_for_an_empty_batch_without_reading(self, session: AsyncSession, db: StoredWorld) -> None:
    async with statements(session) as sent:
      assert await db.preview([]) == []
    assert sent == []
