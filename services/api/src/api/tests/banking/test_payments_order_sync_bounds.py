"""Port of src/lib/payments/orders/__tests__/sync.test.ts, what bounds a run of the status sync (api.transactions.payments.order_sync and
order_sync_banks): its budget, the banks taking turns, and the payments planned for a later day.

One assertion of isDueForStatusRead has no counterpart: a provider_status_at that is no date (the column is a timestamptz)."""

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.run_budget import run_budget
from api.models.user import User
from api.tests.banking.ingest_world import failing_statement
from api.tests.banking.payment_order_world import minutes_ago
from api.tests.banking.payment_signing_world import RCVD, bank_error, picked, progress
from api.tests.banking.payment_sync_world import ACSP, Budget, SyncWorld, down, failing_for, no_banks, reads, sync_world
from api.transactions.payments import order_sync
from api.transactions.payments.order_status import SCHEDULED_PAYMENT_READ_EVERY_MS
from api.transactions.payments.order_sync import SIGNING_PASS_RESERVE_MS, is_due_for_status_read
from api.transactions.payments.order_sync_banks import UNANSWERED_READS_PER_BANK
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

HANDELSBANKEN, NORDEA, SWEDBANK = "HANDSESS", "NDEASESS", "SWEDSESS"
FAILED = progress("failed", failure="SIGNING_SESSION_EXPIRED")


@pytest.fixture(autouse=True)
def _no_banks() -> Iterator[None]:
  yield from no_banks()


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> SyncWorld:
  return await sync_world(session, company, user, monkeypatch)


@pytest.mark.asyncio
class TestTheBudget:
  async def test_is_asked_before_each_bank_read_and_the_rest_is_left_counted_for_the_next_run(self, world: SyncWorld) -> None:
    # Seen 2026-11-10 04:30: twelve unanswered reads took the whole 300 s and the platform killed the run.
    bank = world.signs()
    for name in ("o1", "o2", "o3"):
      await world.at_bank(name)
    result = await world.sync(Budget(True, False))
    assert reads(bank) == ["o1"]
    assert picked(result, "checked", "deferred", "banksNotAnswering", "errors") == (1, 2, 0, 0)
    [line] = world.logged("payment status sync left payments for the next run")
    assert picked(line, "level", "deferred", "banksNotAnswering") == ("warn", 2, 0)

  async def test_a_run_reads_at_most_200_payments_oldest_answer_first_with_the_id_as_tie_break(self, world: SyncWorld) -> None:
    assert order_sync._BATCH_LIMIT == 200
    world.monkeypatch.setattr(order_sync, "_BATCH_LIMIT", 4)
    bank = world.signs()
    same = minutes_ago(30)
    for name, answered in (("new", minutes_ago(10)), ("tie1", same), ("tie2", same), ("old", minutes_ago(60)), ("never", None)):
      await world.at_bank(name, provider_status_at=answered)
    result = await world.sync()
    assert reads(bank) == ["never", "old", "tie1", "tie2"]
    assert picked(result, "checked", "deferred") == (4, 1)


@pytest.mark.asyncio
class TestTheBudgetOfAnAbandonedSigning:
  async def test_it_waits_for_the_next_run_when_the_budget_is_spent_before_it(self, world: SyncWorld) -> None:
    bank = world.signs(poll_signing=FAILED)
    batches = [await world.held_at("a", "ESSESESS", 90), await world.held_at("b", "ESSESESS", 80)]
    result = await world.sync(Budget(False))
    # The two signings, and their two payments in the read of every payment.
    assert picked(result, "checked", "abandoned", "deferred") == (0, 0, 4)
    assert bank.calls == []
    assert [(await world.batch(b))["status"] for b in batches] == ["awaiting_signature"] * 2

  async def test_it_is_never_called_abandoned_on_half_its_payments(self, world: SyncWorld) -> None:
    bank = world.signs(poll_signing=FAILED)
    batch, orders = await world.held({}, {})
    # Time for the signing and its first read, none for the second.
    result = await world.sync(Budget(True, True, False))
    assert [len(bank.asked(name)) for name in ("get_payment_state", "poll_signing", "cancel_payment")] == [1, 0, 0]
    assert ((await world.batch(batch))["status"], await world.statuses(orders)) == ("awaiting_signature", ["awaiting_signature"] * 2)
    assert picked(result, "abandoned", "checked") == (0, 1)
    assert result["deferred"] >= 1

  async def test_it_is_not_ended_once_the_budget_is_spent_and_the_next_run_ends_it(self, world: SyncWorld) -> None:
    bank = world.signs(poll_signing=FAILED)
    batch, _ = await world.held()
    # Time for the signing, its read and the BankID read; none left to start the cancels.
    budget = Budget(True, True, True, False)
    assert (await world.sync(budget))["abandoned"] == 0
    assert [len(bank.asked(name)) for name in ("poll_signing", "cancel_payment")] == [1, 0]
    assert (await world.batch(batch))["status"] == "awaiting_signature"
    # A signing is started only in the first half of the read budget.
    assert budget.asked[0] == SIGNING_PASS_RESERVE_MS == 90_000

    assert (await world.sync())["abandoned"] == 1
    assert len(bank.asked("cancel_payment")) == 1
    assert (await world.batch(batch))["status"] == "failed"

  async def test_it_is_not_asked_about_its_bankid_once_the_budget_is_spent(self, world: SyncWorld) -> None:
    bank = world.signs(poll_signing=FAILED)
    batch, _ = await world.held()
    result = await world.sync(Budget(True, True, False))
    assert [len(bank.asked(name)) for name in ("get_payment_state", "poll_signing")] == [1, 0]
    assert (await world.batch(batch))["status"] == "awaiting_signature"
    assert result["deferred"] >= 1

  async def test_at_a_bank_that_is_not_answering_it_goes_last_and_so_do_the_banks_payments_read_after(self, world: SyncWorld) -> None:
    bank = world.signs(get_payment_state=failing_for(("a1", "c1")), poll_signing=progress("pending"))
    await world.held_at("a1", HANDELSBANKEN, 50)
    await world.held_at("c1", HANDELSBANKEN, 40)
    await world.held_at("b1", "ESSESESS", 30)
    result = await world.sync()
    # a1 goes unanswered: the next Handelsbanken signing waits until SEB's is worked, then is asked. Then every payment at the bank is
    # read: SEB's before Handelsbanken's.
    assert reads(bank) == ["a1", "b1", "c1", "b1", "a1", "c1"]
    assert picked(result, "banksNotAnswering", "abandoned") == (1, 0)

  async def test_the_bank_gets_its_turn_back_as_soon_as_it_answers(self, world: SyncWorld) -> None:
    bank = world.signs(get_payment_state=failing_for(("a1",)), poll_signing=progress("pending"))
    await world.held_at("a1", HANDELSBANKEN, 50)
    await world.held_at("c1", HANDELSBANKEN, 40)
    h1, s1 = await world.at_bank("h1", HANDELSBANKEN), await world.at_bank("s1")
    await world.change("payment_orders", h1, {"provider_status_at": None})
    await world.change("payment_orders", s1, {"provider_status_at": None})
    await world.sync()
    # c1 is answered, so Handelsbanken is answering again when the payments are read: a1, the oldest, keeps its place ahead of s1.
    assert reads(bank)[:4] == ["a1", "c1", "a1", "s1"]


@pytest.mark.asyncio
class TestTheBanksTakeTurns:
  async def seed(self, world: SyncWorld, *names: str) -> None:
    for name in names:
      await world.at_bank(name, HANDELSBANKEN if name.startswith("h") else "ESSESESS")

  async def test_each_with_its_oldest_answer_first(self, world: SyncWorld) -> None:
    bank = world.signs()
    await self.seed(world, "h1", "h2", "h3", "s1", "s2")
    await world.sync()
    assert reads(bank) == ["h1", "s1", "h2", "s2", "h3"]

  async def test_still_reads_the_other_payments_of_a_bank_where_two_always_go_unanswered_after_every_other_bank(self, world: SyncWorld) -> None:
    # Two payments whose read fails on every run keep the oldest answer and are first in every run.
    bank = world.signs(get_payment_state=failing_for(("h1", "h2")))
    await self.seed(world, "h1", "h2", "h3", "s1", "s2")
    result = await world.sync()
    assert UNANSWERED_READS_PER_BANK == 1
    assert reads(bank) == ["h1", "s1", "s2", "h2", "h3"]
    assert picked(result, "checked", "errors", "banksNotAnswering", "deferred") == (5, 2, 1, 0)

  async def test_reads_every_answering_bank_before_going_back_to_one_that_is_down(self, world: SyncWorld) -> None:
    bank = world.signs(get_payment_state=failing_for(("h1", "h2", "h3", "h4")))
    await self.seed(world, "h1", "h2", "h3", "h4", "s1", "s2", "s3")
    result = await world.sync()
    assert reads(bank) == ["h1", "s1", "s2", "s3", "h2", "h3", "h4"]
    assert picked(result, "checked", "errors", "banksNotAnswering") == (7, 4, 1)

  async def test_reads_a_fourth_bank_in_full_when_three_are_down_at_once_each_unanswered_read_a_30_s_timeout(self, world: SyncWorld) -> None:
    clock = 0

    async def state(party: Any, *_: Any) -> dict[str, Any]:
      nonlocal clock
      if party["debtorBic"] == SWEDBANK:
        clock += 30_000
        raise down(502)
      clock += 500
      return RCVD

    bank = world.signs(get_payment_state=state)
    # Swedbank and two sparbanker behind its BIC down together: each is its own connection at the provider.
    for letter, sparbank in (("a", None), ("b", "08999"), ("c", "08327")):
      for n in (1, 2, 3):
        await world.at_bank(f"{letter}{n}", SWEDBANK, sparbank)
    for n in (1, 2, 3):
      await world.at_bank(f"d{n}", NORDEA)

    # The cron's budget: reads start until 180 s into the run.
    result = await world.sync(run_budget(0, 180_000, lambda: clock))

    # One timeout per bank that is down (90 s), then Nordea in full, then the rest of the time on the banks that are down.
    assert reads(bank) == ["a1", "b1", "c1", "d1", "d2", "d3", "a2", "b2", "c2"]
    assert picked(result, "banksNotAnswering", "deferred") == (3, 3)

  async def test_takes_a_refusal_for_an_answer_the_bank_is_there_and_keeps_its_turn(self, world: SyncWorld) -> None:
    # Production since 2026-10-30: three payments whose read SEB and Länsförsäkringar refuse (FORMAT_ERROR) on every run.
    bank = world.signs(get_payment_state=failing_for(("o1",), lambda: bank_error("FORMAT_ERROR", 400)))
    await self.seed(world, "o1", "o2", "h1", "h2")
    result = await world.sync()
    assert reads(bank) == ["o1", "h1", "o2", "h2"]
    assert picked(result, "checked", "errors", "banksNotAnswering") == (4, 1, 0)


@pytest.mark.asyncio
class TestAPaymentPlannedForALaterDay:
  async def planned(self, world: SyncWorld, name: str, hours_ago: int) -> UUID:
    return await world.at_bank(name, status="accepted", provider_status_at=minutes_ago(hours_ago * 60))

  async def ask_cancel(self, world: SyncWorld, order: UUID, days_ago: int) -> None:
    await world.session.execute(
      text("""
        INSERT INTO payment_order_events (company_id, payment_order_id, event_type, occurred_at) VALUES (:c, :o, 'cancel_requested', :at)
      """),
      {"c": world.company, "o": order, "at": minutes_ago(days_ago * 24 * 60)},
    )

  async def test_is_read_when_its_last_answer_is_six_hours_old_and_skipped_before_that(self, world: SyncWorld) -> None:
    bank = world.signs(get_payment_state=ACSP)
    await self.planned(world, "old", 7)
    await self.planned(world, "fresh", 1)
    assert picked(await world.sync(), "checked", "deferred") == (1, 0)
    assert reads(bank) == ["old"]

  async def test_is_read_on_every_run_once_someone_has_asked_the_bank_to_cancel_it(self, world: SyncWorld) -> None:
    bank = world.signs(get_payment_state=ACSP)
    await self.ask_cancel(world, await self.planned(world, "asked", 1), 6)
    await self.ask_cancel(world, await self.planned(world, "long-ago", 1), 8)
    await self.planned(world, "fresh", 1)
    await world.sync()
    assert reads(bank) == ["asked"]

  async def test_is_left_to_its_six_hours_and_every_other_payment_still_read_when_the_cancel_requests_cannot_be_read(self, world: SyncWorld) -> None:
    bank = world.signs(get_payment_state=ACSP)
    await self.ask_cancel(world, await self.planned(world, "fresh", 1), 1)
    # Signed and due today: read on every run.
    await world.at_bank("o1", status="accepted", provider_status_at=minutes_ago(60), requested_execution_date=date.fromisoformat(today_iso_stockholm()))
    async with failing_statement(world.session, "occurred_at >= ", "canceling statement due to statement timeout"):
      result = await world.sync()
    assert reads(bank) == ["o1"]
    assert picked(result, "checked", "errors") == (1, 0)
    [line] = world.errors("cancel requests of planned payments could not be read")
    assert line["error"] == "canceling statement due to statement timeout"


class TestIsDueForStatusRead:
  # 09:00 in Stockholm on 12 November 2026.
  NOW = datetime(2026, 11, 12, 8, tzinfo=UTC)
  EVERY = timedelta(milliseconds=SCHEDULED_PAYMENT_READ_EVERY_MS)
  QUARTER = timedelta(minutes=15)

  def due(self, status: str, day: str, answered: timedelta | None, *, now: datetime = NOW, cancel_asked: bool = False) -> bool:
    order = {"status": status, "requested_execution_date": date.fromisoformat(day), "provider_status_at": now - answered if answered else None}
    return is_due_for_status_read(order, now, cancel_asked)

  def test_a_payment_planned_for_a_later_day_every_six_hours_not_every_run(self) -> None:
    assert not self.due("accepted", "2027-04-01", self.QUARTER)
    assert not self.due("accepted", "2026-11-14", self.EVERY - timedelta(milliseconds=1))
    assert self.due("accepted", "2026-11-14", self.EVERY)
    assert self.due("accepted", "2027-04-01", None)

  @pytest.mark.parametrize("day", ["2026-11-13", "2026-11-12", "2026-11-01"])
  def test_a_payment_the_bank_pays_today_or_tomorrow_or_should_have_paid_on_every_run(self, day: str) -> None:
    assert self.due("accepted", day, timedelta(minutes=1))

  @pytest.mark.parametrize("status", ["submitted", "awaiting_signature", "awaiting_second_signer"])
  def test_every_payment_nobody_has_signed_yet_on_every_run_whatever_its_date(self, status: str) -> None:
    assert self.due(status, "2027-04-01", timedelta(minutes=1))

  def test_a_planned_payment_on_every_run_while_a_cancel_of_it_is_asked_for(self) -> None:
    assert self.due("accepted", "2027-04-01", self.QUARTER, cancel_asked=True)
    assert not self.due("accepted", "2027-04-01", self.QUARTER)

  def test_counts_the_day_on_the_swedish_calendar(self) -> None:
    # 23:30 UTC on the 12th is 00:30 on the 13th in Stockholm: the 14th is tomorrow there.
    late = datetime(2026, 11, 12, 23, 30, tzinfo=UTC)
    assert add_days_iso(today_iso_stockholm(late), 1) == "2026-11-14"
    assert self.due("accepted", "2026-11-14", timedelta(minutes=1), now=late)
    assert not self.due("accepted", "2026-11-15", timedelta(minutes=1), now=late)
