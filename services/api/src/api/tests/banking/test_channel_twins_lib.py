"""Port of src/lib/transactions/__tests__/channel-twins.test.ts (23): api.transactions.channel_twins. plan_twins is pure;
prepare_move_twins and apply_twins run on real rows and write the real processing_history row."""

from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.audit import processing_history
from api.common.composition.ledger_move_twins import LEDGER_MOVE_TWINS
from api.common.db_error import DatabaseError
from api.models.user import User
from api.tests.banking.categorize_fakes import insert_row, posted_entry
from api.tests.banking.conftest import insert_cash_account, refuse
from api.tests.banking.ingest_world import failing_statement, statements
from api.transactions import channel_twins
from api.transactions.channel_twins import ApplyTwinsOptions, StoredBankRow, TwinsPlan, apply_twins, plan_twins, prepare_move_twins
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

FILE_ACCOUNT = "cash-file"
FEED_ACCOUNT = "cash-feed"
FILE_SEEN = "2026-10-30T10:12:16+00:00"
FEED_SEEN = "2026-11-04T07:36:43+00:00"
NOTHING: TwinsPlan = {"set_aside": [], "over_booked_buckets": 0}

_seq = iter(range(1, 1_000_000))


def row(channel: str, day: str, amount: Any, is_open: bool, **overrides: Any) -> dict[str, Any]:
  """A statement-file row (imported 2026-10-30) or a bank-feed row (arrived 2026-11-04)."""
  is_file = channel == "file"
  return {
    "id": f"{channel}-{next(_seq):06d}",
    "date": day,
    "amount": amount,
    "currency": "SEK",
    "import_source": "csv_seb" if is_file else "open_payments",
    "bank_connection_id": None if is_file else "conn-1",
    "created_at": FILE_SEEN if is_file else FEED_SEEN,
    "cash_account_id": FILE_ACCOUNT if is_file else FEED_ACCOUNT,
    "is_ignored": False,
    "open": is_open,
    **overrides,
  }


def pair(gone: Mapping[str, Any], kept: Mapping[str, Any]) -> dict[str, str]:
  return {"transaction_id": gone["id"], "twin_transaction_id": kept["id"]}


def ids(plan: TwinsPlan) -> list[str]:
  return sorted(s["transaction_id"] for s in plan["set_aside"])


class TestPlanTwins:
  # crm#1701: statement files booked on a manual 1930 account, the bank's feed on 1935, then moved onto 1930.
  def test_sets_aside_the_feed_copy_of_a_movement_the_statement_file_already_booked(self) -> None:
    file, feed = row("file", "2026-03-02", -450, False), row("feed", "2026-03-02", -450, True)
    assert plan_twins([feed], [file]) == {"set_aside": [pair(feed, file)], "over_booked_buckets": 0}

  def test_keeps_one_of_two_open_copies_the_earlier_side_whichever_side_is_named_first(self) -> None:
    file, feed = row("file", "2026-07-01", 1200, True), row("feed", "2026-07-01", 1200, True)
    assert plan_twins([feed], [file])["set_aside"] == [pair(feed, file)]
    assert plan_twins([file], [feed])["set_aside"] == [pair(feed, file)]

  def test_sets_aside_the_open_file_row_when_the_feed_copy_is_the_one_booked(self) -> None:
    file, feed = row("file", "2026-07-01", 1200, True), row("feed", "2026-07-01", 1200, False)
    assert plan_twins([feed], [file])["set_aside"] == [pair(file, feed)]

  def test_keeps_one_row_per_movement_when_a_day_has_several_of_the_same_amount_each_twin_named_once(self) -> None:
    files = [row("file", "2026-05-05", 99, False), row("file", "2026-05-05", 99, True)]
    feeds = [row("feed", "2026-05-05", 99, True), row("feed", "2026-05-05", 99, True)]
    plan = plan_twins(feeds, files)
    assert ids(plan) == sorted(r["id"] for r in feeds)
    assert len({s["twin_transaction_id"] for s in plan["set_aside"]}) == 2

  # Same-day rows of one amount cannot be told apart, so a side goes whole or not at all.
  def test_sets_aside_the_whole_all_open_side_when_the_other_side_holds_a_booking_never_a_mix(self) -> None:
    early, late = "2026-10-01T00:00:00+00:00", "2026-10-20T00:00:00+00:00"
    files = [row("file", "2026-05-05", 1250, False, created_at=late), row("file", "2026-05-05", 1250, True, created_at=late)]
    feeds = [row("feed", "2026-05-05", 1250, True, created_at=early), row("feed", "2026-05-05", 1250, True, created_at=early)]
    # The later side (files) holds a booking, so the earlier side (feed) goes whole.
    assert ids(plan_twins(feeds, files)) == sorted(r["id"] for r in feeds)

  def test_leaves_a_day_with_bookings_on_both_sides_for_a_person(self) -> None:
    files = [row("file", "2026-05-05", 1250, False), row("file", "2026-05-05", 1250, True)]
    feeds = [row("feed", "2026-05-05", 1250, False), row("feed", "2026-05-05", 1250, True)]
    assert plan_twins(feeds, files) == {"set_aside": [], "over_booked_buckets": 1}

  def test_never_sets_aside_rows_when_the_side_kept_has_lost_one_of_its_rows(self) -> None:
    files = [row("file", "2026-05-05", 99, False), row("file", "2026-05-05", 99, True, is_ignored=True)]
    feeds = [row("feed", "2026-05-05", 99, True), row("feed", "2026-05-05", 99, True)]
    # The feed could go whole only if the files still held both movements.
    assert plan_twins(feeds, files)["set_aside"] == []

  # A second run, or a move back, must find nothing to do.
  def test_counts_rows_already_set_aside_so_a_second_run_sets_aside_nothing_more(self) -> None:
    files = [row("file", "2026-05-05", 99, False), row("file", "2026-05-05", 99, True)]
    feeds = [row("feed", "2026-05-05", 99, True), row("feed", "2026-05-05", 99, True)]
    aside = set(ids(plan_twins(feeds, files)))
    assert len(aside) == 2

    def after(rows: list[dict[str, Any]]) -> list[StoredBankRow]:
      return [{**r, "is_ignored": True, "open": False} if r["id"] in aside else r for r in rows]

    assert plan_twins(after(feeds), after(files))["set_aside"] == []

  def test_leaves_an_asymmetric_day_alone_a_movement_only_one_side_has_is_real(self) -> None:
    feeds = [row("feed", "2026-05-05", 99, True), row("feed", "2026-05-05", 99, True)]
    assert plan_twins(feeds, [row("file", "2026-05-05", 99, False)])["set_aside"] == []

  def test_pairs_only_across_the_two_sides_never_rows_of_one_side(self) -> None:
    assert plan_twins([row("feed", "2026-01-02", 10, True), row("feed", "2026-01-02", 10, True)], [])["set_aside"] == []
    assert plan_twins([row("feed", "2026-01-03", 10, True)], [row("file", "2026-01-02", 10, False)])["set_aside"] == []
    assert plan_twins([row("feed", "2026-01-02", 11, True)], [row("file", "2026-01-02", 10, False)])["set_aside"] == []

  def test_never_pairs_rows_of_two_currencies(self) -> None:
    assert plan_twins([row("feed", "2026-01-02", 10, True, currency="EUR")], [row("file", "2026-01-02", 10, False)])["set_aside"] == []

  def test_never_treats_a_hand_entered_row_as_a_copy(self) -> None:
    manual = row("feed", "2026-01-02", 10, True, import_source="manual", bank_connection_id=None)
    assert plan_twins([manual], [row("file", "2026-01-02", 10, False)])["set_aside"] == []

  def test_reports_a_day_booked_more_times_than_it_has_movements_and_leaves_it_for_a_person(self) -> None:
    assert plan_twins([row("feed", "2026-02-02", 300, False)], [row("file", "2026-02-02", 300, False)]) == {"set_aside": [], "over_booked_buckets": 1}

  def test_compares_amounts_in_ore_so_a_numeric_string_matches_its_number(self) -> None:
    file, feed = row("file", "2026-04-01", -1301.25, False), row("feed", "2026-04-01", "-1301.25", True)
    assert plan_twins([feed], [file])["set_aside"] == [pair(feed, file)]


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, feed: UUID, file: UUID) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.feed = str(feed)
    self.file = str(file)
    self.correlation_id = str(uuid4())
    self.actor = {"type": "user", "id": str(user.id)}
    self.options: ApplyTwinsOptions = {"actor": self.actor, "correlation_id": self.correlation_id, "reason": "ledger_move"}

  async def tx(self, channel: str, account: str, **columns: Any) -> str:
    is_file = channel == "file"
    values = {
      "user_id": self.user.id,
      "company_id": self.company,
      "cash_account_id": account,
      "date": date(2026, 3, 2),
      "description": "Kortköp",
      "amount": -450,
      "currency": "SEK",
      "import_source": "csv_seb" if is_file else "open_payments",
      "created_at": datetime(2026, 10, 30, tzinfo=UTC) if is_file else datetime(2026, 11, 4, tzinfo=UTC),
      **columns,
    }
    return str(await insert_row(self.session, "transactions", **values))

  async def merged(self, **columns: Any) -> TwinsPlan:
    """A feed row and its twin, both on the feed account now, as the save left them."""
    file = await self.tx("file", self.feed)
    feed = await self.tx("feed", self.feed, **columns)
    return {"set_aside": [{"transaction_id": feed, "twin_transaction_id": file}], "over_booked_buckets": 0}

  async def ignored(self) -> set[str]:
    found = await self.session.execute(text("SELECT id::text FROM transactions WHERE company_id = :c AND is_ignored"), {"c": self.company})
    return set(found.scalars())

  async def history(self) -> list[dict[str, Any]]:
    found = await self.session.execute(text("SELECT * FROM processing_history WHERE company_id = :c"), {"c": self.company})
    return [dict(r) for r in found.mappings()]


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> World:
  feed = await insert_cash_account(session, company, ledger_account="1935")
  return World(session, company, user, feed, await insert_cash_account(session, company, ledger_account="1930"))


@pytest.mark.asyncio
class TestPrepareMoveTwins:
  async def test_plans_across_the_moving_account_and_the_target_accounts_read_only(
    self, session: AsyncSession, company: UUID, user: User, world: World
  ) -> None:
    file = await world.tx("file", world.file, journal_entry_id=await posted_entry(session, company, user))
    feed = await world.tx("feed", world.feed)
    async with statements(session) as sent:
      plan = await prepare_move_twins(session, company, world.feed, [world.file, world.feed])
    assert plan == {"set_aside": [{"transaction_id": feed, "twin_transaction_id": file}], "over_booked_buckets": 0}
    assert not any("UPDATE" in s for s in sent)

  async def test_an_invoice_linked_copy_is_not_plain_open_work(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.tx("file", world.file, supplier_invoice_id=uuid4())
    await world.tx("feed", world.feed, invoice_id=uuid4())
    assert await prepare_move_twins(session, company, world.feed, [world.file]) == {"set_aside": [], "over_booked_buckets": 1}

  async def test_plans_nothing_when_two_accounts_sit_on_the_target_they_could_be_two_bank_accounts(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    async with statements(session) as sent:
      assert await prepare_move_twins(session, company, world.feed, [world.file, str(uuid4())]) == NOTHING
    assert sent == []

  async def test_plans_nothing_without_another_account_to_compare_with(self, session: AsyncSession, company: UUID, world: World) -> None:
    async with statements(session) as sent:
      assert await prepare_move_twins(session, company, world.feed, [world.feed]) == NOTHING
    assert sent == []


@pytest.mark.asyncio
class TestApplyTwins:
  async def test_ignores_a_copy_that_sits_on_one_account_with_its_twin_with_every_ignore_guard_and_records_it(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    plan = await world.merged()
    async with statements(session) as sent:
      done = await apply_twins(session, company, plan, world.options)
    assert done == plan["set_aside"]
    assert await world.ignored() == {plan["set_aside"][0]["transaction_id"]}
    [write] = [s for s in sent if "UPDATE transactions" in s]
    assert "is_ignored = false" in write and "journal_entry_id IS NULL" in write and "company_id = " in write
    [event] = await world.history()
    assert event["event_type"] == "BankTransactionTwinsIgnored"
    assert event["aggregate_type"] == "BankTransaction"
    assert str(event["aggregate_id"]) == world.feed
    assert str(event["correlation_id"]) == world.correlation_id
    assert event["actor"] == world.actor
    assert event["payload"] == {"cash_account_id": world.feed, "reason": "ledger_move", "count": 1, "set_aside": plan["set_aside"]}

  async def test_leaves_a_pair_the_save_did_not_put_on_one_account(self, session: AsyncSession, company: UUID, world: World) -> None:
    feed, file = await world.tx("feed", world.feed), await world.tx("file", world.file)
    plan: TwinsPlan = {"set_aside": [{"transaction_id": feed, "twin_transaction_id": file}], "over_booked_buckets": 0}
    assert await apply_twins(session, company, plan, world.options) == []
    assert await world.ignored() == set()
    assert await world.history() == []

  @pytest.mark.parametrize("since", ["booked", "invoice", "supplier_invoice"])
  async def test_leaves_a_row_booked_or_linked_since_the_plan_and_records_nothing(
    self, session: AsyncSession, company: UUID, user: User, world: World, since: str
  ) -> None:
    columns = {
      "booked": {"journal_entry_id": await posted_entry(session, company, user)},
      "invoice": {"invoice_id": uuid4()},
      "supplier_invoice": {"supplier_invoice_id": uuid4()},
    }[since]
    assert await apply_twins(session, company, await world.merged(**columns), world.options) == []
    assert await world.ignored() == set()
    assert await world.history() == []

  # A failure part way must not leave set-aside rows unrecorded.
  async def test_records_the_rows_of_earlier_chunks_when_a_later_chunk_fails_then_reraises(
    self, session: AsyncSession, company: UUID, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    pairs = [(await world.merged())["set_aside"][0] for _ in range(150)]
    read = channel_twins._rows
    open_reads = 0

    async def second_open_read_times_out(s: AsyncSession, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
      nonlocal open_reads
      open_reads += "open_bank_rows" in sql
      if open_reads == 2:
        async with failing_statement(s, "open_bank_rows", "statement timeout", "57014"):
          return await read(s, sql, params)
      return await read(s, sql, params)

    monkeypatch.setattr(channel_twins, "_rows", second_open_read_times_out)
    with pytest.raises(DatabaseError, match="^statement timeout$") as refused:
      await apply_twins(session, company, {"set_aside": pairs, "over_booked_buckets": 0}, world.options)
    assert refused.value.code == "57014"
    [event] = await world.history()
    assert event["payload"]["count"] == 100
    assert {s["transaction_id"] for s in event["payload"]["set_aside"]} == await world.ignored() == {p["transaction_id"] for p in pairs[:100]}

  async def test_keeps_the_rows_set_aside_when_the_record_cannot_be_written(self, session: AsyncSession, company: UUID, world: World) -> None:
    plan = await world.merged()
    async with refuse(session, "processing_history", "INSERT", "fk violation"):
      assert len(await apply_twins(session, company, plan, world.options)) == 1
    assert await world.ignored() == {plan["set_aside"][0]["transaction_id"]}
    assert await world.history() == []

  async def test_writes_the_record_with_a_scripts_own_session(
    self, session: AsyncSession, company: UUID, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    own = cast(AsyncSession, object())
    seen: list[tuple[Any, processing_history.AppendEventInput]] = []

    async def append(s: AsyncSession, event: processing_history.AppendEventInput) -> UUID:
      seen.append((s, event))
      return uuid4()

    monkeypatch.setattr(processing_history, "append_processing_history_with_session", append)
    await apply_twins(session, company, await world.merged(), {**world.options, "reason": "repair", "history_session": own})
    [(used, event)] = seen
    assert used is own
    assert event.event_type == "BankTransactionTwinsIgnored"
    assert event.payload["reason"] == "repair"

  async def test_the_ledger_moves_plugged_in_answer_plans_before_the_save_and_sets_aside_after_it(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    feed, file = await world.tx("feed", world.feed), await world.tx("file", world.file)
    plan = await LEDGER_MOVE_TWINS.prepare(session, company, world.feed, [world.file])
    await session.execute(text("UPDATE transactions SET cash_account_id = :a WHERE id = :id"), {"a": UUID(world.feed), "id": UUID(file)})
    assert await LEDGER_MOVE_TWINS.apply(session, company, plan, {"actor_user_id": str(world.user.id), "correlation_id": world.correlation_id}) == 1
    assert await world.ignored() == {feed}
    [event] = await world.history()
    assert event["actor"] == world.actor
