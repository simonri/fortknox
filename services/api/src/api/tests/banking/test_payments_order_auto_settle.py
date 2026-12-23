"""Settling and linking a bank payment order by its own debit (api.transactions.payments.order_auto_settle), against the migrated
database and its settlement trigger. Focused cases of src/lib/payments/orders/__tests__/auto-settle.test.ts and link-by-debit.test.ts,
whose whole suites come with banking.api.14: what books, what refuses, who links the order and what the order's log says. One case
books through the real bookSupplierBankMatch and engine; the rest replace it by the payment row it writes.

The TS's session/service writer split (orderWriter) has no counterpart: Fortknox has one session (DECISIONS banking.delta.18)."""

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.conftest import insert_transaction, refuse
from api.tests.banking.ingest_world import IngestLog, failing_statement
from api.tests.fixtures.payment_orders import DEBTOR_IBAN, CreatedOrder, InvoiceWorld, create_order, insert_supplier_payment, move_order, read_order
from api.tests.ledger.conftest import insert_account, insert_period
from api.transactions.payments import order_auto_settle
from api.transactions.payments.order_auto_settle import link_order_to_debit, load_open_payment_orders, settle_order_with_debit
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

AMOUNT = "737.5"
DAY, NEXT_DAY = date(2026, 3, 16), date(2026, 3, 17)


class World:
  def __init__(self, session: AsyncSession, invoice: InvoiceWorld, user: User) -> None:
    self.session, self.invoice, self.user = session, invoice, user
    self.company = invoice.company_id
    self.log = IngestLog([])
    self.booked: list[dict[str, Any]] = []

  async def order(self, status: Any = "accepted") -> CreatedOrder:
    order = await create_order(self.session, self.invoice, AMOUNT)
    await move_order(self.session, order.id, status)
    return order

  async def debit(self, amount: Any = AMOUNT, day: date = DAY, **columns: Any) -> UUID:
    from decimal import Decimal

    return await insert_transaction(
      self.session, self.company, self.user.id, cash_account_id=self.invoice.cash_account_id, amount=-Decimal(amount), tx_date=day, **columns
    )

  async def settle(self, order: CreatedOrder, debit: UUID, basis: str = "payee") -> dict[str, Any]:
    args = {"order": {"id": str(order.id), "company_id": str(self.company)}, "transaction": {"id": str(debit)}}
    return await settle_order_with_debit(self.session, {**args, "confidence": 0.98, "basis": basis, "log": self.log})

  async def link(self, order_id: UUID, debit: UUID) -> dict[str, Any]:
    args = {"order": {"id": str(order_id), "company_id": str(self.company)}, "transaction": {"id": str(debit)}}
    return await link_order_to_debit(self.session, {**args, "basis": "payee", "log": self.log})

  async def matched(self, order_id: UUID) -> list[dict[str, Any]]:
    rows = await self.session.execute(
      text("SELECT from_status, to_status, detail FROM payment_order_events WHERE payment_order_id = :o AND event_type = 'matched'"), {"o": order_id}
    )
    return [dict(row) for row in rows.mappings()]

  async def tax_order(self, *, signed: bool = True, day: date = DAY) -> UUID:
    """The skattekonto order the bank still answers RCVD for, in a signing BankID finished (or did not)."""
    batch = uuid4()
    await self.session.execute(
      text("""
        INSERT INTO payment_order_batches (id, company_id, user_id, provider, signing_target, status, signed_at, order_count, total_amount, currency)
        VALUES (:id, :c, :u, 'open_payments', 'payment', :status, :signed, 1, 12345, 'SEK')
      """),
      {
        "id": batch,
        "c": self.company,
        "u": self.user.id,
        "status": "signed" if signed else "awaiting_signature",
        "signed": datetime(2026, 3, 15, 17, 9, tzinfo=UTC) if signed else None,
      },
    )
    order_id = (
      await self.session.execute(
        text("""
          INSERT INTO payment_orders (
            company_id, user_id, purpose, status, amount, currency, requested_execution_date, cash_account_id, debtor_snapshot,
            payee_type, payee_bankgiro, payee_name, payee_source, reference_type, reference, idempotency_key)
          VALUES (:c, :u, 'skattekonto', 'draft', 12345, 'SEK', :day, :cash, CAST(:debtor AS jsonb),
                  'bankgiro', '50501055', 'Skatteverket', 'skatteverket', 'ocr', '1655446688087', :key)
          RETURNING id
        """),
        {
          "c": self.company,
          "u": self.user.id,
          "day": day,
          "cash": self.invoice.cash_account_id,
          "debtor": f'{{"iban": "{DEBTOR_IBAN}", "bic": "ESSESESS", "currency": "SEK"}}',
          "key": str(uuid4()),
        },
      )
    ).scalar_one()
    await self.session.execute(text("UPDATE payment_orders SET status = 'approved' WHERE id = :o"), {"o": order_id})
    await self.session.execute(
      text(
        """UPDATE payment_orders SET status = 'submitted', batch_id = :b, provider = 'open_payments', provider_payment_id = 'pay-tax-1',
                  submitted_at = now() WHERE id = :o"""
      ),
      {"b": batch, "o": order_id},
    )
    await self.session.execute(text("UPDATE payment_orders SET status = 'awaiting_signature' WHERE id = :o"), {"o": order_id})
    return order_id


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> World:
  from api.tests.fixtures.payment_orders import seed_supplier_invoice
  from api.tests.fixtures.pg import Seeded

  registration = await posted_entry(session, company, user, [("6110", 590, 0), ("2641", 147.5, 0), ("2440", 0, 737.5)])
  invoice = await seed_supplier_invoice(session, AMOUNT, Seeded(company_id=company, user_id=user.id, fiscal_period_id=uuid4()))
  await session.execute(text("UPDATE supplier_invoices SET registration_journal_entry_id = :e WHERE id = :i"), {"e": registration, "i": invoice.invoice_id})
  return World(session, invoice, user)


@pytest.fixture
def booking(world: World, monkeypatch: pytest.MonkeyPatch) -> World:
  """bookSupplierBankMatch replaced by the payment row it writes, which is what the settlement trigger and the link read."""

  async def book(session: AsyncSession, args: dict[str, Any]) -> dict[str, Any]:
    world.booked.append(args)
    await insert_supplier_payment(session, world.invoice, AMOUNT, UUID(args["transaction"]["id"]))
    return {"ok": True, "journalEntryId": "je-1"}

  monkeypatch.setattr(order_auto_settle, "book_supplier_bank_match", book)
  return world


class TestSettleOrderWithDebit:
  async def test_books_the_debit_against_the_orders_invoice_through_the_real_engine(self, world: World) -> None:
    await set_settings(world.session, world.company, accounting_method="accrual")
    await insert_period(world.session, world.company, world.user.id)
    for account in ("1930", "2440"):
      await insert_account(world.session, world.company, world.user.id, account)
    order, debit = await world.order(), await world.debit()
    settled = await world.settle(order, debit)
    assert (settled["ok"], settled.get("linkedBy")) == (True, "debit"), (settled, world.log.lines)
    lines = await world.session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY account_number"),
      {"e": settled["journalEntryId"]},
    )
    assert [(a, float(d), float(c)) for a, d, c in lines] == [("1930", 0.0, 737.5), ("2440", 737.5, 0.0)]
    status = await world.session.scalar(text("SELECT status FROM supplier_invoices WHERE id = :i"), {"i": world.invoice.invoice_id})
    assert status == "paid"
    # The same debit again: the order is settled, nothing is booked twice.
    assert (await world.settle(order, debit))["reason"] == "order_not_open"

  async def test_books_as_the_person_who_approved_with_the_rule_as_the_basis_and_the_trigger_settles_an_executed_order(self, booking: World) -> None:
    order, debit = await booking.order("executed"), await booking.debit()
    settled = await booking.settle(order, debit)
    assert settled == {"ok": True, "journalEntryId": "je-1", "orderLinked": True, "linkedBy": "trigger"}
    [args] = booking.booked
    assert args["userId"] == str(booking.user.id)
    assert args["match"] == {
      "action": "auto_matched",
      "method": "payment_order",
      "confidence": 0.98,
      "newState": {"payment_order_id": str(order.id), "confidence": 0.98, "matched_by": "payee"},
    }
    assert args["linkBasis"] == {"basis": "rule_counterparty", "evidence": {"rule_id": "payment_order:payee", "score": 0.98}}

  async def test_links_an_order_the_bank_has_not_reported_executed_yet_itself_with_an_event(self, booking: World) -> None:
    order, debit = await booking.order("accepted"), await booking.debit()
    assert (await booking.settle(order, debit))["linkedBy"] == "debit"
    row = await read_order(booking.session, order.id)
    assert (row["status"], row["matched_transaction_id"]) == ("executed", debit)
    assert row["executed_at"] is not None
    [event] = await booking.matched(order.id)
    assert (event["from_status"], event["to_status"]) == ("accepted", "executed")
    assert (event["detail"]["by"], event["detail"]["matched_by"], event["detail"]["transaction_id"]) == ("debit", "payee", str(debit))

  async def test_refuses_what_moved_since_the_match_and_books_nothing(self, booking: World) -> None:
    order = await booking.order()
    assert (await booking.settle(order, await booking.debit(is_ignored=True)))["reason"] == "transaction_not_open"
    apart = await booking.settle(order, await booking.debit("737.51"))
    assert (apart["reason"], apart["details"]) == ("amount_mismatch", {"transaction_amount": -737.51, "order_amount": 737.5})
    await booking.session.execute(text("UPDATE supplier_invoices SET remaining_amount = 700 WHERE id = :i"), {"i": booking.invoice.invoice_id})
    closed = await booking.settle(order, await booking.debit())
    assert (closed["reason"], closed["details"]) == ("invoice_not_matchable", {"invoice_status": "approved", "remaining_amount": 700.0})
    assert booking.booked == []

  async def test_a_booking_refusal_keeps_its_code_and_an_unexpected_failure_is_a_refusal(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    order, debit = await world.order(), await world.debit()

    async def refuses(_session: Any, _args: Any) -> dict[str, Any]:
      return {"ok": False, "code": "PERIOD_LOCKED", "details": {"x": 1}}

    async def fails(session: AsyncSession, _args: Any) -> dict[str, Any]:
      await session.execute(text("SELECT 1 / 0"))
      return {}

    monkeypatch.setattr(order_auto_settle, "book_supplier_bank_match", refuses)
    assert await world.settle(order, debit) == {"ok": False, "reason": "booking_failed", "code": "PERIOD_LOCKED", "details": {"x": 1}}
    monkeypatch.setattr(order_auto_settle, "book_supplier_bank_match", fails)
    assert (await world.settle(order, debit))["code"] == "UNEXPECTED_ERROR"
    assert (await read_order(world.session, order.id))["status"] == "accepted"

  async def test_an_order_that_cannot_be_linked_is_an_error_with_its_id_and_the_booking_stands(self, booking: World) -> None:
    order, debit = await booking.order("accepted"), await booking.debit()
    async with refuse(booking.session, "payment_orders", message="link refused"):
      settled = await booking.settle(order, debit)
    assert (settled["ok"], settled["orderLinked"], settled["linkedBy"]) == (True, False, None)
    [line] = [entry for entry in booking.log.lines if entry["level"] == "error"]
    assert (line["orderId"], line["error"]) == (str(order.id), "link refused")
    paid = await booking.session.scalar(text("SELECT count(*) FROM supplier_invoice_payments WHERE transaction_id = :t"), {"t": debit})
    assert paid == 1


class TestLoadOpenPaymentOrders:
  async def test_loads_the_signed_unmatched_orders_within_the_lookback(self, booking: World) -> None:
    order = await booking.order("accepted")
    assert [o["id"] for o in await load_open_payment_orders(booking.session, booking.company)] == [str(order.id)]
    assert await load_open_payment_orders(booking.session, uuid4()) == []
    assert await load_open_payment_orders(booking.session, booking.company, datetime.now(UTC) + timedelta(days=61)) == []
    await booking.settle(order, await booking.debit())
    assert await load_open_payment_orders(booking.session, booking.company) == []

  async def test_an_unsent_order_is_not_loaded_and_a_failed_read_is_an_empty_list(self, world: World) -> None:
    await world.order("approved")
    assert await load_open_payment_orders(world.session, world.company) == []
    async with failing_statement(world.session, "FROM payment_orders"):
      assert await load_open_payment_orders(world.session, world.company) == []

  async def test_loads_the_rcvd_order_of_a_finished_signing_as_signed_and_drops_one_whose_signing_is_open(self, world: World) -> None:
    signed = await world.tax_order()
    await world.tax_order(signed=False, day=NEXT_DAY)
    [order] = await load_open_payment_orders(world.session, world.company)
    assert order["id"] == str(signed)
    assert order["signed_at"].startswith("2026-03-15T17:09:00")


class TestLinkOrderToDebit:
  TEXT = "5050-1055 Betalning"

  async def test_moves_the_order_of_a_finished_signing_to_executed_on_its_debits_day_and_books_nothing(self, world: World) -> None:
    order_id, debit = await world.tax_order(), await world.debit("12345", description=self.TEXT)
    assert await world.link(order_id, debit) == {"ok": True, "fromStatus": "awaiting_signature"}
    row = await read_order(world.session, order_id)
    assert (row["status"], row["matched_transaction_id"], row["supplier_invoice_payment_id"]) == ("executed", debit, None)
    assert row["executed_at"] == datetime(2026, 3, 16, tzinfo=UTC)
    [event] = await world.matched(order_id)
    assert event["detail"] == {
      "transaction_id": str(debit),
      "by": "debit",
      "method": "payment_order",
      "matched_by": "payee",
      "purpose": "skattekonto",
      "debit_date": "2026-03-16",
    }
    # Linked once: neither the order nor the debit is taken again.
    assert (await world.link(order_id, debit))["reason"] == "order_not_linkable"
    assert (await world.link(await world.tax_order(day=NEXT_DAY), debit))["reason"] == "transaction_linked_elsewhere"

  async def test_leaves_an_unfinished_signing_and_a_debit_of_another_amount(self, world: World) -> None:
    debit = await world.debit("12345", description=self.TEXT)
    assert (await world.link(await world.tax_order(signed=False, day=NEXT_DAY), debit))["reason"] == "order_not_linkable"
    order_id = await world.tax_order()
    assert (await world.link(order_id, await world.debit("12344", description=self.TEXT)))["reason"] == "debit_does_not_match"
    assert (await read_order(world.session, order_id))["status"] == "awaiting_signature"

  async def test_a_refused_link_is_an_error_with_the_order_id(self, world: World) -> None:
    order_id, debit = await world.tax_order(), await world.debit("12345", description=self.TEXT)
    async with refuse(world.session, "payment_orders", message="no link"):
      assert await world.link(order_id, debit) == {"ok": False, "reason": "link_failed"}
    [line] = world.log.lines
    assert (line["level"], line["orderId"], line["error"]) == ("error", str(order_id), "no link")
    assert await world.matched(order_id) == []
