"""Port of tests/pg/payment-order-settlement.pg.test.ts (20261010090100_payment_order_settlement.sql): the
transactions payment-reference columns; the trigger that settles a bank payment order when the payment row that books
its invoice lands (by the order's own end-to-end id from any state the bank may still report, by amount only once the
bank reported it executed, never by a row naming another of our payments); and the trigger that clears the
settlement when that row is deleted, keeping the order closed while another order covers the invoice.

The triggers are kept SQL (settle_payment_order_on_supplier_payment, unsettle_payment_order_on_supplier_payment_delete)
and run. create_payment_orders is a python_service RPC that banking ports with prepare.ts (stub
api.transactions.payments.create_orders.create_payment_orders): the orders are written by
tests/fixtures/payment_orders.create_order, which writes what the RPC's INSERT writes, and the RPC's own refusal
(already_in_payment while an order's money left unmatched) is asserted in needs_stub tests: the second half of 'opens
the order again', 'answers an order created while a match is undone' and the 'no third order' step of scenario B.

The invoice-before-order lock case needs a second connection that sees committed rows: it runs in a scratch database
of its own (tests/fixtures/scratch.py).
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from uuid import UUID

import pytest
import pytest_asyncio
from api.tests.fixtures.payment_orders import (
  CreatedOrder,
  InvoiceWorld,
  SeedStatus,
  create_order,
  insert_debit,
  insert_supplier_payment,
  move_order,
  read_order,
  seed_supplier_invoice,
)
from api.tests.fixtures.pg import insert_transaction, seed_company
from api.tests.fixtures.scratch import scratch_database
from api.transactions.payments.create_orders import create_payment_orders
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

pytestmark = pytest.mark.asyncio

D = Decimal


async def seed_order(session: AsyncSession, status: SeedStatus) -> tuple[InvoiceWorld, CreatedOrder]:
  world = await seed_supplier_invoice(session)
  order = await create_order(session, world, "737.5")
  await move_order(session, order.id, status)
  return world, order


async def matched_by(session: AsyncSession, order_id: UUID) -> list[str | None]:
  rows = await session.execute(
    text("SELECT detail ->> 'by' FROM payment_order_events WHERE payment_order_id = :id AND event_type = 'matched'"), {"id": order_id}
  )
  return list(rows.scalars())


async def create_ten_kronor(session: AsyncSession, world: InvoiceWorld) -> dict[str, object]:
  """createOrder(ctx, 10) through the RPC."""
  order = {
    "supplier_invoice_id": str(world.invoice_id),
    "amount": 10,
    "currency": "SEK",
    "requested_execution_date": "2026-10-20",
    "cash_account_id": str(world.cash_account_id),
    "debtor_snapshot": {"iban": "SE3550000000054910000003", "bic": "ESSESESS", "currency": "SEK"},
    "payee_type": "bankgiro",
    "payee_bankgiro": "50501055",
    "payee_name": "Derome Bygg AB",
    "payee_source": "supplier",
    "reference_type": "ocr",
    "reference": "4400112233",
    "idempotency_key": "ten-kronor",
  }
  return await create_payment_orders(session, world.company_id, [order], world.user_id)


def subset(row: dict[str, object], expected: dict[str, object]) -> dict[str, object]:
  return {k: row[k] for k in expected}


class TestTransactionsPaymentReferenceColumns:
  async def test_stores_the_end_to_end_id_and_value_date_a_bank_reports(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=D("-737.5"))
    await session.execute(
      text("UPDATE transactions SET end_to_end_id = 'ACC123', value_date = '2026-10-21', provider_transaction_id = 'tx-at-bank' WHERE id = :id"),
      {"id": tx},
    )
    rows = (
      await session.execute(
        text("SELECT end_to_end_id, value_date::text, provider_transaction_id FROM transactions WHERE company_id = :c AND end_to_end_id = 'ACC123'"),
        {"c": s.company_id},
      )
    ).all()
    assert [tuple(r) for r in rows] == [("ACC123", "2026-10-21", "tx-at-bank")]


class TestSettlingABankPaymentOrder:
  async def test_settles_an_accepted_order_when_the_matched_bank_row_carries_its_end_to_end_id(self, session: AsyncSession) -> None:
    world, order = await seed_order(session, "accepted")
    tx = await insert_debit(session, world, "737.5", order.end_to_end_id)
    payment = await insert_supplier_payment(session, world, "737.5", tx)

    row = await read_order(session, order.id)
    assert subset(row, {"status": 0, "supplier_invoice_payment_id": 0, "matched_transaction_id": 0}) == {
      "status": "executed",
      "supplier_invoice_payment_id": payment,
      "matched_transaction_id": tx,
    }
    assert row["executed_at"] is not None
    assert await matched_by(session, order.id) == ["end_to_end_id"]

  async def test_never_promotes_an_order_the_bank_has_not_executed_on_another_debit_of_the_same_amount_scenario_a(self, session: AsyncSession) -> None:
    # A second signer is still pending at the bank; the person paid the same amount by hand in the netbank, and that
    # debit is matched to the invoice.
    world, order = await seed_order(session, "awaiting_second_signer")
    manual = await insert_debit(session, world, "737.5", "NOTPROVIDED")
    await insert_supplier_payment(session, world, "737.5", manual)
    assert subset(await read_order(session, order.id), {"status": 0, "supplier_invoice_payment_id": 0}) == {
      "status": "awaiting_second_signer",
      "supplier_invoice_payment_id": None,
    }

    accepted, accepted_order = await seed_order(session, "accepted")
    no_id = await insert_debit(session, accepted, "737.5", None)
    await insert_supplier_payment(session, accepted, "737.5", no_id)
    assert subset(await read_order(session, accepted_order.id), {"status": 0, "supplier_invoice_payment_id": 0}) == {
      "status": "accepted",
      "supplier_invoice_payment_id": None,
    }

  async def test_leaves_the_order_alone_for_a_different_amount_and_for_a_manual_payment_before_the_bank_executed(self, session: AsyncSession) -> None:
    world, order = await seed_order(session, "accepted")
    tx = await insert_debit(session, world, "500", order.end_to_end_id)
    await insert_supplier_payment(session, world, "500", tx)
    assert subset(await read_order(session, order.id), {"status": 0, "supplier_invoice_payment_id": 0}) == {
      "status": "accepted",
      "supplier_invoice_payment_id": None,
    }

    other, other_order = await seed_order(session, "accepted")
    await insert_supplier_payment(session, other, "737.5", None)
    assert subset(await read_order(session, other_order.id), {"status": 0, "supplier_invoice_payment_id": 0}) == {
      "status": "accepted",
      "supplier_invoice_payment_id": None,
    }

  async def test_settles_an_executed_order_by_a_payment_of_the_same_amount_but_not_by_a_debit_naming_another_of_our_payments(
    self, session: AsyncSession
  ) -> None:
    world, order = await seed_order(session, "executed")
    payment = await insert_supplier_payment(session, world, "737.5", None)
    assert subset(await read_order(session, order.id), {"status": 0, "supplier_invoice_payment_id": 0, "matched_transaction_id": 0}) == {
      "status": "executed",
      "supplier_invoice_payment_id": payment,
      "matched_transaction_id": None,
    }

    other, other_order = await seed_order(session, "executed")
    foreign = await insert_debit(session, other, "737.5", "ACC" + "a" * 32)
    await insert_supplier_payment(session, other, "737.5", foreign)
    assert subset(await read_order(session, other_order.id), {"status": 0, "supplier_invoice_payment_id": 0}) == {
      "status": "executed",
      "supplier_invoice_payment_id": None,
    }

  async def test_resolves_an_order_whose_bank_outcome_was_unknown_by_its_own_debit(self, session: AsyncSession) -> None:
    world, order = await seed_order(session, "submitted_unknown")
    assert (await read_order(session, order.id))["outcome_unknown_at"] is not None
    tx = await insert_debit(session, world, "737.5", order.end_to_end_id)
    payment = await insert_supplier_payment(session, world, "737.5", tx)
    assert subset(await read_order(session, order.id), {"status": 0, "supplier_invoice_payment_id": 0, "outcome_unknown_at": 0}) == {
      "status": "executed",
      "supplier_invoice_payment_id": payment,
      "outcome_unknown_at": None,
    }

  async def test_settles_by_an_end_to_end_id_the_bank_wrote_in_capitals_and_never_by_amount_on_one_of_ours_in_capitals(self, session: AsyncSession) -> None:
    world, order = await seed_order(session, "accepted")
    tx = await insert_debit(session, world, "737.5", order.end_to_end_id.upper())
    payment = await insert_supplier_payment(session, world, "737.5", tx)
    assert subset(await read_order(session, order.id), {"status": 0, "supplier_invoice_payment_id": 0}) == {
      "status": "executed",
      "supplier_invoice_payment_id": payment,
    }

    other, other_order = await seed_order(session, "executed")
    foreign = await insert_debit(session, other, "737.5", "ACC" + "A" * 32)
    await insert_supplier_payment(session, other, "737.5", foreign)
    assert subset(await read_order(session, other_order.id), {"status": 0, "supplier_invoice_payment_id": 0}) == {
      "status": "executed",
      "supplier_invoice_payment_id": None,
    }

  async def test_settles_by_the_end_to_end_id_an_earlier_claim_of_the_order_used(self, session: AsyncSession) -> None:
    world, order = await seed_order(session, "accepted")
    earlier = "ACC" + "c" * 32
    await session.execute(
      text("""
        INSERT INTO payment_order_events (company_id, payment_order_id, event_type, from_status, to_status, detail)
        VALUES (:c, :id, 'submitted', 'approved', 'submitted', jsonb_build_object('previous_end_to_end_id', CAST(:e AS text)))
      """),
      {"c": world.company_id, "id": order.id, "e": earlier},
    )
    tx = await insert_debit(session, world, "737.5", earlier)
    payment = await insert_supplier_payment(session, world, "737.5", tx)
    assert subset(await read_order(session, order.id), {"status": 0, "supplier_invoice_payment_id": 0}) == {
      "status": "executed",
      "supplier_invoice_payment_id": payment,
    }
    assert await matched_by(session, order.id) == ["end_to_end_id"]

  async def test_never_settles_an_order_the_bank_does_not_have(self, session: AsyncSession) -> None:
    world, order = await seed_order(session, "approved")
    tx = await insert_debit(session, world, "737.5", order.end_to_end_id)
    await insert_supplier_payment(session, world, "737.5", tx)
    assert subset(await read_order(session, order.id), {"status": 0, "supplier_invoice_payment_id": 0}) == {
      "status": "approved",
      "supplier_invoice_payment_id": None,
    }


async def undone_match(session: AsyncSession) -> tuple[InvoiceWorld, CreatedOrder]:
  world, order = await seed_order(session, "accepted")
  tx = await insert_debit(session, world, "737.5", order.end_to_end_id)
  payment = await insert_supplier_payment(session, world, "737.5", tx)
  await session.execute(text("DELETE FROM supplier_invoice_payments WHERE id = :id"), {"id": payment})
  return world, order


async def scenario_b(session: AsyncSession) -> tuple[InvoiceWorld, CreatedOrder, UUID, UUID]:
  """A pays 600 and is settled by its debit, B pays the remaining 400 and is still open, and A's match is undone:
  answers the world, A, A's debit and B."""
  world = await seed_supplier_invoice(session, "1000")
  a = await create_order(session, world, "600")
  await move_order(session, a.id, "executed")
  a_debit = await insert_debit(session, world, "600", a.end_to_end_id)
  a_payment = await insert_supplier_payment(session, world, "600", a_debit)
  await session.execute(text("UPDATE supplier_invoices SET status = 'partially_paid', remaining_amount = 400 WHERE id = :id"), {"id": world.invoice_id})
  b = await create_order(session, world, "400")

  # Undoing A's match no longer collides with B on the one-open-order index.
  await session.execute(text("DELETE FROM supplier_invoice_payments WHERE id = :id"), {"id": a_payment})
  return world, a, a_debit, b.id


async def b_gone(session: AsyncSession, world: InvoiceWorld, b_id: UUID) -> None:
  await session.execute(text("UPDATE supplier_invoices SET remaining_amount = 1000, status = 'approved' WHERE id = :id"), {"id": world.invoice_id})
  await session.execute(text("UPDATE payment_orders SET status = 'cancelled', cancelled_at = now() WHERE id = :id"), {"id": b_id})


class TestUndoingTheMatchThatSettledAnOrder:
  async def test_opens_the_order_again(self, session: AsyncSession) -> None:
    _, order = await undone_match(session)
    assert subset(await read_order(session, order.id), {"status": 0, "supplier_invoice_payment_id": 0, "matched_transaction_id": 0, "matched_at": 0}) == {
      "status": "executed",
      "supplier_invoice_payment_id": None,
      "matched_transaction_id": None,
      "matched_at": None,
    }
    unmatched = (
      await session.execute(text("SELECT event_type FROM payment_order_events WHERE payment_order_id = :id AND event_type = 'unmatched'"), {"id": order.id})
    ).all()
    assert len(unmatched) == 1

  @pytest.mark.needs_stub("api.transactions.payments.create_orders.create_payment_orders")
  async def test_opens_the_order_again_blocking_a_second_payment_until_it_is_matched(self, session: AsyncSession) -> None:
    world, _ = await undone_match(session)
    answer = await create_ten_kronor(session, world)
    assert (answer["ok"], answer["code"]) == (False, "already_in_payment")

  @pytest.mark.needs_stub("api.transactions.payments.create_orders.create_payment_orders")
  async def test_answers_an_order_created_while_a_match_is_undone_with_a_refusal_never_an_error(self, scratch_engine: AsyncEngine) -> None:
    world, payment = await committed_settled_order(scratch_engine)
    async with AsyncSession(scratch_engine) as undo, AsyncSession(scratch_engine) as creating:
      await undo.execute(text("DELETE FROM supplier_invoice_payments WHERE id = :id"), {"id": payment})
      pending = asyncio.ensure_future(create_ten_kronor(creating, world))
      await asyncio.sleep(0.3)
      await undo.commit()
      answer = await pending
      await creating.rollback()
    assert (answer["ok"], answer["code"]) == (False, "already_in_payment")

  async def test_keeps_the_settled_order_closed_while_another_order_covers_the_invoice_scenario_b(self, session: AsyncSession) -> None:
    world, a, a_debit, b_id = await scenario_b(session)
    a_after = await read_order(session, a.id)
    assert subset(a_after, {"status": 0, "supplier_invoice_payment_id": 0, "matched_transaction_id": 0}) == {
      "status": "executed",
      "supplier_invoice_payment_id": None,
      "matched_transaction_id": None,
    }
    assert a_after["matched_at"] is not None
    kept = (
      await session.execute(
        text("""
          SELECT detail ->> 'kept_closed', detail ->> 'open_payment_order_id'
          FROM payment_order_events WHERE payment_order_id = :id AND event_type = 'unmatched'
        """),
        {"id": a.id},
      )
    ).all()
    assert [tuple(r) for r in kept] == [("true", str(b_id))]
    assert (await read_order(session, b_id))["status"] == "draft"

    # A's money left and is not matched; B goes. (That no third order is created then is the RPC's refusal, below.)
    await b_gone(session, world, b_id)

    # Matching A's debit again settles A.
    again = await insert_supplier_payment(session, world, "600", a_debit)
    assert subset(await read_order(session, a.id), {"status": 0, "supplier_invoice_payment_id": 0}) == {
      "status": "executed",
      "supplier_invoice_payment_id": again,
    }

  @pytest.mark.needs_stub("api.transactions.payments.create_orders.create_payment_orders")
  async def test_scenario_b_creates_no_third_order_for_money_that_left_unmatched_even_after_b_is_gone(self, session: AsyncSession) -> None:
    world, _, _, b_id = await scenario_b(session)
    await b_gone(session, world, b_id)
    answer = await create_ten_kronor(session, world)
    assert (answer["ok"], answer["code"]) == (False, "already_in_payment")


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "payment_order_settlement") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(scratch_url, pool_size=3)
  try:
    yield engine
  finally:
    await engine.dispose()


async def committed_settled_order(engine: AsyncEngine) -> tuple[InvoiceWorld, UUID]:
  """An accepted order settled by its debit, committed so a second connection sees it: the world and the payment."""
  async with AsyncSession(engine) as seed:
    world, order = await seed_order(seed, "accepted")
    payment = await insert_supplier_payment(seed, world, "737.5", await insert_debit(seed, world, "737.5", order.end_to_end_id))
    await seed.commit()
  return world, payment


class TestUndoLockOrder:
  async def test_takes_the_invoice_before_the_order_so_an_undone_match_and_a_claim_never_deadlock(self, scratch_engine: AsyncEngine) -> None:
    world, payment = await committed_settled_order(scratch_engine)
    async with AsyncSession(scratch_engine) as undo, AsyncSession(scratch_engine) as other:
      await undo.execute(text("DELETE FROM supplier_invoice_payments WHERE id = :id"), {"id": payment})
      # A claim locks the invoice before the order: it must find the invoice held already, never only the order.
      with pytest.raises(DBAPIError, match="could not obtain lock"):
        await other.execute(text("SELECT id FROM supplier_invoices WHERE id = :id FOR UPDATE NOWAIT"), {"id": world.invoice_id})
      await other.rollback()
      await undo.rollback()
