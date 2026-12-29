"""Port of src/extensions/general/woocommerce/__tests__/skipped-orders.test.ts.

The TS queued Supabase answers; here the list is a real extension_data row, and the other run writes it between this run's read and
write (SkippedList)."""

from typing import Any
from uuid import UUID

import pytest
from api.accounts.ops import DbResult
from api.models.user import User
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.webshops.woocommerce_store import SCOPE, SkippedList, stored_entry
from api.woocommerce.repository import WooCommerceRepository
from api.woocommerce.skipped_orders import (
  SKIPPED_ORDERS_STATUS_LIMIT,
  SKIPPED_ORDERS_WRITE_ATTEMPTS,
  SkippedOrdersChange,
  SkippedOrdersWriteResult,
  SkippedSighting,
  apply_skipped_orders_change,
  merge_skipped_orders,
  parse_skipped_orders,
  skipped_orders_key,
  skipped_orders_status,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

T1 = "2026-09-01T00:00:00.000Z"
T2 = "2026-09-02T00:00:00.000Z"
DAY = "2026-08-01"


def sighting(order_id: int = 7, **overrides: Any) -> SkippedSighting:
  seen: Any = {"order_id": order_id, "order_number": str(order_id), "order_date": DAY, "currency": "&euro;", **overrides}
  return seen


def sighted(*orders: SkippedSighting, resolved: tuple[int, ...] = ()) -> SkippedOrdersChange:
  return SkippedOrdersChange(sighted=orders, resolved_order_ids=resolved)


class TestMergeSkippedOrders:
  def test_adds_a_sighted_order_with_first_and_last_seen_set_to_now(self) -> None:
    assert merge_skipped_orders([], sighted(sighting()), T1) == [
      {"order_id": 7, "order_number": "7", "order_date": DAY, "currency": "&euro;", "first_seen_at": T1, "last_seen_at": T1}
    ]

  def test_dedupes_by_order_id_keeping_first_seen_at_and_refreshing_the_rest(self) -> None:
    first = merge_skipped_orders([], sighted(sighting()), T1)
    [entry] = merge_skipped_orders(first, sighted(sighting(order_number="W-7", currency="??")), T2)
    assert (entry["order_number"], entry["currency"], entry["first_seen_at"], entry["last_seen_at"]) == ("W-7", "??", T1, T2)

  def test_removes_a_resolved_order_and_leaves_the_others(self) -> None:
    listed = merge_skipped_orders([], sighted(sighting(7), sighting(8)), T1)
    assert [o["order_id"] for o in merge_skipped_orders(listed, sighted(resolved=(7,)), T2)] == [8]

  def test_treats_an_order_reported_as_both_sighted_and_resolved_as_resolved(self) -> None:
    assert merge_skipped_orders([], sighted(sighting(), resolved=(7,)), T1) == []

  def test_orders_the_list_by_order_date_then_id(self) -> None:
    change = sighted(sighting(3, order_date="2026-08-05"), sighting(2), sighting(1), sighting(9, order_date=None))
    assert [o["order_id"] for o in merge_skipped_orders([], change, T1)] == [9, 1, 2, 3]

  def test_truncates_a_runaway_currency_value(self) -> None:
    [entry] = merge_skipped_orders([], sighted(sighting(currency="x" * 500)), T1)
    assert len(entry["currency"]) == 32


def test_parse_drops_malformed_entries_and_tolerates_a_missing_value() -> None:
  good = {"order_id": 7, "order_number": "7", "order_date": None, "currency": "kr", "first_seen_at": T1, "last_seen_at": T1}
  assert parse_skipped_orders({"orders": [good, {"order_id": "x"}, None]}) == [good]
  assert parse_skipped_orders(None) == []
  assert parse_skipped_orders({"orders": "nope"}) == []


def test_status_keeps_the_exact_count_but_hands_the_panel_a_bounded_slice() -> None:
  many = merge_skipped_orders([], sighted(*(sighting(i + 1) for i in range(SKIPPED_ORDERS_STATUS_LIMIT + 5))), T1)
  status = skipped_orders_status(many)
  assert status["count"] == SKIPPED_ORDERS_STATUS_LIMIT + 5
  assert len(status["orders"]) == SKIPPED_ORDERS_STATUS_LIMIT


def test_the_key_is_per_store_scope_so_a_reconnect_of_the_same_store_keeps_the_list() -> None:
  assert skipped_orders_key("shop.example.se") == "skipped_currency_orders:shop.example.se"


@pytest.fixture
def listed(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> SkippedList:
  return SkippedList(session, company, user, monkeypatch)


async def apply(listed: SkippedList, change: SkippedOrdersChange) -> SkippedOrdersWriteResult:
  return await apply_skipped_orders_change(WooCommerceRepository(listed.session, str(listed.company)), str(listed.user.id), SCOPE, change, T2)


@pytest.mark.asyncio
class TestApplySkippedOrdersChange:
  async def test_merges_into_the_fresh_row_when_another_writer_changed_it_after_the_stale_read(self, listed: SkippedList) -> None:
    await listed.store(stored_entry(7))
    listed.then_store(stored_entry(7), stored_entry(9))
    assert await apply(listed, sighted(sighting(8))) == "written"
    assert sorted(await listed.ids()) == [7, 8, 9]
    assert listed.reads == 2

  async def test_keeps_one_runs_removal_and_another_runs_addition(self, listed: SkippedList) -> None:
    await listed.store(stored_entry(7), stored_entry(8))
    listed.then_store(stored_entry(7), stored_entry(8), stored_entry(9))
    assert await apply(listed, sighted(resolved=(7,))) == "written"
    assert await listed.ids() == [8, 9]

  async def test_does_not_resurrect_an_entry_another_run_removed_after_the_stale_read(self, listed: SkippedList) -> None:
    await listed.store(stored_entry(7), stored_entry(8))
    listed.then_store(stored_entry(8))
    await apply(listed, sighted(sighting(10)))
    assert await listed.ids() == [8, 10]

  async def test_retries_on_a_lost_insert_race_and_then_updates_the_row_the_other_run_created(self, listed: SkippedList) -> None:
    listed.then_store(stored_entry(9, day="2026-08-02"))
    assert await apply(listed, sighted(sighting())) == "written"
    assert await listed.ids() == [7, 9]

  async def test_removes_the_row_under_the_same_condition_when_the_list_empties(self, listed: SkippedList) -> None:
    await listed.store(stored_entry(7))
    listed.then_store(stored_entry(7), stored_entry(8))
    # The row moved after the read, so the first removal takes nothing with it.
    assert await apply(listed, sighted(resolved=(7,))) == "written"
    assert await listed.ids() == [8]
    assert await apply(listed, sighted(resolved=(8,))) == "written"
    assert await listed.orders() is None

  async def test_reports_contention_after_the_bounded_attempts_having_stored_nothing(self, listed: SkippedList) -> None:
    await listed.store(stored_entry(9))
    for _ in range(SKIPPED_ORDERS_WRITE_ATTEMPTS):
      listed.then_store(stored_entry(9))
    assert await apply(listed, sighted(sighting())) == "contended"
    assert listed.reads == SKIPPED_ORDERS_WRITE_ATTEMPTS
    assert await listed.ids() == [9]

  async def test_fails_on_a_read_error_instead_of_merging_into_an_empty_list(self, listed: SkippedList, monkeypatch: pytest.MonkeyPatch) -> None:
    await listed.store(stored_entry(9))
    monkeypatch.setattr(WooCommerceRepository, "skipped_orders_row", AsyncSpy(DbResult([], DBAPIError("SELECT", None, Exception("timeout")))))
    assert await apply(listed, sighted(sighting())) == "failed"
    assert await listed.ids() == [9]

  async def test_reads_nothing_for_an_empty_page_and_writes_nothing_when_the_merge_is_a_no_op(self, listed: SkippedList) -> None:
    assert await apply(listed, sighted()) == "unchanged"
    assert listed.reads == 0
    await listed.store(stored_entry(9))
    assert await apply(listed, sighted(resolved=(7,))) == "unchanged"
    assert (listed.reads, await listed.ids()) == (1, [9])

  async def test_writes_a_refreshed_sighting_once(self, listed: SkippedList) -> None:
    await listed.store(stored_entry(7))
    assert await apply(listed, sighted(sighting())) == "written"
    # The same sighting at the same moment differs in nothing.
    assert await apply(listed, sighted(sighting())) == "unchanged"
