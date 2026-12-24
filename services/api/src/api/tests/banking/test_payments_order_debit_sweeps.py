"""Port of src/lib/payments/orders/__tests__/sync.test.ts, the status sync's two debit sweeps (api.transactions.payments.order_debit_sweeps),
against the migrated database: an executed order is booked with its debit through the real engine by a cron with no user, and an order
without an invoice is only linked to its own."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.db import DBContext, set_session_context
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.banking.ingest_world import failing_statement
from api.tests.banking.payment_signing_world import RCVD, TAX, picked
from api.tests.banking.payment_sync_world import Budget, SyncWorld, no_banks, sync_world
from api.tests.ledger.conftest import insert_account, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DAY = date(2026, 10, 13)
SETTLED, LEFT = "executed payment order settled with its debit", "executed payment order left unsettled"


@pytest.fixture(autouse=True)
def _no_banks() -> Iterator[None]:
  yield from no_banks()


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> SyncWorld:
  """The bank is reachable and answers RCVD; the run is a cron's."""
  world = await sync_world(session, company, user, monkeypatch)
  world.signs(get_payment_state=RCVD)
  return world


@dataclass
class Arcim:
  """An executed payment of 10,00 whose Swedbank debit came to the feed while the bank had not yet reported it executed."""

  world: SyncWorld
  user: User
  order: UUID
  invoice: UUID

  async def debit(self, **columns: Any) -> UUID:
    values = {"import_source": "open_payments", "description": "EXEMPEL SYSTEMS BG 0000055778815", "value_date": DAY, **columns}
    return await insert_transaction(self.world.session, self.world.company, self.user.id, cash_account_id=self.world.account, amount=-10, tx_date=DAY, **values)

  async def sync(self, *budgets: Any) -> dict[str, Any]:
    await set_session_context(self.world.session, DBContext(actor_type="cron"))
    return await self.world.sync(*budgets)

  async def payments(self) -> list[dict[str, Any]]:
    rows = await self.world.session.execute(
      text("SELECT transaction_id, amount, user_id, journal_entry_id FROM supplier_invoice_payments WHERE supplier_invoice_id = :i"), {"i": self.invoice}
    )
    return [dict(row) for row in rows.mappings()]


@pytest_asyncio.fixture
async def arcim(world: SyncWorld, user: User) -> Arcim:
  session, company = world.session, world.company
  await set_settings(session, company, accounting_method="accrual")
  await insert_period(session, company, user.id, start=date(2026, 1, 1), end=date(2026, 12, 31))
  for account in ("1930", "2440"):
    await insert_account(session, company, user.id, account)
  registration = await posted_entry(session, company, user, [("6110", 8, 0), ("2641", 2, 0), ("2440", 0, 10)])
  order = await world.at_bank(
    "arcim",
    status="executed",
    amount=Decimal(10),
    payee_bankgiro="55778815",
    payee_name="Exempel Systems AB",
    requested_execution_date=DAY,
    executed_at=datetime.now(UTC) - timedelta(hours=1),
  )
  invoice = (await world.row(order))["supplier_invoice_id"]
  amounts = {"subtotal": 8, "vat_amount": 2, "total": 10, "remaining_amount": 10}
  await world.change("supplier_invoices", invoice, {**amounts, "registration_journal_entry_id": registration})
  return Arcim(world, user, order, invoice)


class TestExecutedOrders:
  async def test_settles_the_order_with_the_debit_already_in_the_feed_on_the_first_run(self, arcim: Arcim) -> None:
    world, debit = arcim.world, await arcim.debit()
    result = await arcim.sync()
    assert picked(result, "settledByDebit", "errors", "checked") == (1, 0, 0), world.log.lines
    # Booked as the user who approved the order: Dr 2440 / Cr 1930, 10,00 on the debit's day.
    [payment] = await arcim.payments()
    assert picked(payment, "transaction_id", "amount", "user_id") == (debit, Decimal(10), world.user)
    lines = await world.session.execute(
      text("""
        SELECT e.entry_date, e.user_id, l.account_number, l.debit_amount, l.credit_amount
          FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id WHERE e.id = :e ORDER BY l.account_number
      """),
      {"e": payment["journal_entry_id"]},
    )
    assert [tuple(line) for line in lines] == [(DAY, world.user, "1930", 0, 10), (DAY, world.user, "2440", 10, 0)]
    row = await world.session.execute(text("SELECT supplier_invoice_id, journal_entry_id FROM transactions WHERE id = :t"), {"t": debit})
    assert tuple(row.one()) == (arcim.invoice, payment["journal_entry_id"])
    log = await world.session.execute(
      text("SELECT action, match_method, match_confidence, new_state FROM payment_match_log WHERE transaction_id = :t"), {"t": debit}
    )
    [match] = [dict(m) for m in log.mappings()]
    assert picked(match, "action", "match_method") == ("auto_matched", "payment_order")
    assert float(match["match_confidence"]) == 0.98
    assert picked(match["new_state"], "payment_order_id", "matched_by") == (str(arcim.order), "payee")
    [line] = world.logged(SETTLED)
    assert picked(line, "orderId", "transactionId", "basis", "orderLinked") == (str(arcim.order), str(debit), "payee", True)
    # Settled orders leave the read.
    assert (await arcim.sync())["settledByDebit"] == 0

  @pytest.mark.parametrize(
    "apart",
    [{"currency": "EUR"}, {"import_source": "csv"}, {"cash_account_id": None}, {"value_date": None, "date": date(2026, 10, 20)}],
    ids=["currency", "a_file", "another_account", "another_week"],
  )
  async def test_leaves_the_order_alone_when_no_unbooked_debit_of_its_shape_is_in_the_feed(self, arcim: Arcim, apart: dict[str, Any]) -> None:
    assert picked(await arcim.sync(), "settledByDebit", "errors") == (0, 0)
    debit = await arcim.debit()
    async with replica(arcim.world.session):
      sets = ", ".join(f"{column} = :{column}" for column in apart)
      await arcim.world.session.execute(text(f"UPDATE transactions SET {sets} WHERE id = :id"), {**apart, "id": debit})
    assert picked(await arcim.sync(), "settledByDebit", "errors") == (0, 0)
    assert await arcim.payments() == []

  async def test_leaves_the_order_alone_once_it_was_executed_more_than_14_days_ago(self, arcim: Arcim) -> None:
    await arcim.debit()
    await arcim.world.change("payment_orders", arcim.order, {"executed_at": datetime.now(UTC) - timedelta(days=15)})
    assert (await arcim.sync())["settledByDebit"] == 0

  async def test_leaves_the_order_alone_when_two_unbooked_debits_could_be_it_unless_one_names_it(self, arcim: Arcim) -> None:
    await arcim.debit()
    twin = await arcim.debit()
    assert picked(await arcim.sync(), "settledByDebit", "errors") == (0, 0)
    assert await arcim.payments() == []
    end_to_end_id = (await arcim.world.row(arcim.order))["end_to_end_id"]
    await arcim.world.session.execute(text("UPDATE transactions SET end_to_end_id = :e WHERE id = :t"), {"e": end_to_end_id, "t": twin})
    assert (await arcim.sync())["settledByDebit"] == 1
    assert [payment["transaction_id"] for payment in await arcim.payments()] == [twin]

  async def test_leaves_the_order_alone_when_its_debit_was_booked_meanwhile(self, arcim: Arcim) -> None:
    from api.transactions.payments import order_debit_sweeps

    debit, real = await arcim.debit(), order_debit_sweeps.settle_order_with_debit
    by_hand = await posted_entry(arcim.world.session, arcim.world.company, arcim.user)

    async def booked_first(session: AsyncSession, args: Any) -> dict[str, Any]:
      await arcim.world.change("transactions", debit, {"journal_entry_id": by_hand})
      return await real(session, args)

    arcim.world.monkeypatch.setattr(order_debit_sweeps, "settle_order_with_debit", booked_first)
    assert picked(await arcim.sync(), "settledByDebit", "errors") == (0, 0)
    assert await arcim.payments() == []
    assert [line["reason"] for line in arcim.world.logged(LEFT)] == ["transaction_not_open"]

  async def test_a_failing_read_counts_as_an_error_without_undoing_the_statuses_applied_before_it(self, arcim: Arcim) -> None:
    world = arcim.world
    world.signs(get_payment_state={"providerStatus": "ACSC", "status": "executed", "messages": []})
    order = await world.at_bank("o1", status="accepted")
    async with failing_statement(world.session, "executed_at >= ", "connection reset"):
      result = await arcim.sync()
    assert picked(result, "checked", "moved", "settledByDebit", "errors") == (1, 1, 0, 1)
    assert (await world.row(order))["status"] == "executed"

  async def test_runs_on_a_budget_of_its_own_a_run_whose_reads_took_all_their_time_still_looks_for_the_debits(self, arcim: Arcim) -> None:
    await arcim.debit()
    assert picked(await arcim.sync(Budget(False), Budget(True)), "settledByDebit", "deferred", "errors") == (1, 0, 0)

  async def test_leaves_its_rows_counted_for_the_next_run_when_that_budget_is_spent(self, arcim: Arcim) -> None:
    await arcim.debit()
    assert picked(await arcim.sync(Budget(False), Budget(False)), "settledByDebit", "deferred") == (0, 1)
    assert await arcim.payments() == []


class TestOrdersWithoutAnInvoice:
  """The bank answers RCVD for the signed skattekonto order, whose debit is in the feed and booked already."""

  YESTERDAY = date.fromisoformat(add_days_iso(today_iso_stockholm(), -1))

  async def rcvd(self, world: SyncWorld, day: date, **batch: Any) -> UUID:
    signed = {"status": "signed", "signed_at": datetime.now(UTC) - timedelta(days=1), **batch}
    tax = {**TAX, "amount": Decimal(12345), "payee_bankgiro": "50501055", "requested_execution_date": day}
    _, [order] = await world.signing({**tax, "status": "awaiting_signature"}, **signed)
    return order

  async def debit(self, world: SyncWorld, user: User, day: date, **columns: Any) -> UUID:
    entry = await posted_entry(world.session, world.company, user)
    values = {"import_source": "enable_banking", "description": "5050-1055 Betalning", "journal_entry_id": entry, **columns}
    async with replica(world.session):
      return await insert_transaction(world.session, world.company, user.id, cash_account_id=world.account, amount=-12345, tx_date=day, **values)

  async def test_links_the_order_of_a_finished_signing_to_its_booked_debit_and_executes_it_booking_nothing(self, world: SyncWorld, user: User) -> None:
    order, debit = await self.rcvd(world, self.YESTERDAY), await self.debit(world, user, self.YESTERDAY)
    entries = text("SELECT count(*) FROM journal_entries WHERE company_id = :c")
    before = await world.session.scalar(entries, {"c": world.company})
    result = await world.sync()
    assert picked(result, "checked", "moved", "linkedByDebit", "settledByDebit", "errors") == (1, 0, 1, 0, 0), world.log.lines
    midnight = datetime.combine(self.YESTERDAY, datetime.min.time(), UTC)
    assert picked(await world.row(order), "status", "executed_at", "matched_transaction_id") == ("executed", midnight, debit)
    [event] = [e for e in await world.events(order) if e["event_type"] == "matched"]
    assert picked(event, "from_status", "to_status", "provider_status") == ("awaiting_signature", "executed", "RCVD")
    assert await world.session.scalar(entries, {"c": world.company}) == before

  async def test_leaves_an_order_whose_signing_never_finished_however_well_the_debit_fits(self, world: SyncWorld, user: User) -> None:
    order = await self.rcvd(world, self.YESTERDAY, status="created", signed_at=None)
    await self.debit(world, user, self.YESTERDAY)
    assert picked(await world.sync(), "linkedByDebit", "errors") == (0, 0)
    assert await world.statuses([order]) == ["awaiting_signature"]
    assert await world.named(order, "matched") == []

  @pytest.mark.parametrize(("days", "linked"), [(-15, 0), (-14, 1), (1, 1), (2, 0)])
  async def test_looks_at_orders_from_14_days_back_to_tomorrow(self, world: SyncWorld, user: User, days: int, linked: int) -> None:
    day = date.fromisoformat(add_days_iso(today_iso_stockholm(), days))
    await self.rcvd(world, day)
    await self.debit(world, user, day)
    assert picked(await world.sync(), "linkedByDebit", "errors") == (linked, 0)

  async def test_a_debit_another_order_is_linked_to_already_is_not_a_candidate(self, world: SyncWorld, user: User) -> None:
    """Not in the TS: two debits of one shape, the first linked to an earlier order."""
    earlier = await self.rcvd(world, self.YESTERDAY)
    first = await self.debit(world, user, self.YESTERDAY)
    assert (await world.sync())["linkedByDebit"] == 1
    later = await self.rcvd(world, self.YESTERDAY)
    second = await self.debit(world, user, self.YESTERDAY)
    assert picked(await world.sync(), "linkedByDebit", "errors") == (1, 0)
    assert [(await world.row(o))["matched_transaction_id"] for o in (earlier, later)] == [first, second]

  async def test_a_failing_read_is_one_error_and_a_spent_budget_leaves_the_order(self, world: SyncWorld, user: User) -> None:
    await self.rcvd(world, self.YESTERDAY)
    await self.debit(world, user, self.YESTERDAY)
    async with failing_statement(world.session, "requested_execution_date BETWEEN"):
      assert picked(await world.sync(), "linkedByDebit", "errors") == (0, 1)
    assert picked(await world.sync(Budget(True), Budget(False)), "linkedByDebit", "deferred") == (0, 1)
