"""Ports of src/lib/payments/orders/__tests__/failed-payments.test.ts (6) and failed-payment-reason.test.ts (3): the bank payments the
bank did not carry out, and why, in words."""

from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.conftest import replica
from api.tests.banking.ingest_world import failing_statement, statements
from api.tests.fixtures.payment_orders import InvoiceWorld, create_order, move_order, seed_supplier_invoice
from api.tests.fixtures.pg import Seeded
from api.tests.tenancy.test_attribution import EN, SV, translator
from api.transactions.payments.order_failed_payment_reason import failed_payment_reason_text
from api.transactions.payments.order_failed_payments import list_invoices_after_failed_payment
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


def at(day: int, hour: int = 8, minute: int = 0) -> datetime:
  return datetime(2026, 10, day, hour, minute, tzinfo=UTC)


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user

  async def invoice(self, status: str = "approved", due: date = date(2026, 10, 11)) -> InvoiceWorld:
    """An invoice of its own supplier and account; one 1930 per company, so later invoices share the first's."""
    if (account := getattr(self, "account", None)) is not None:
      await self.session.execute(text("UPDATE cash_accounts SET ledger_account = :l WHERE id = :id"), {"l": "1931", "id": account})
    invoice = await seed_supplier_invoice(self.session, "4200", Seeded(company_id=self.company, user_id=self.user.id, fiscal_period_id=uuid4()))
    if account is None:
      self.account = invoice.cash_account_id
    await self.session.execute(
      text("UPDATE supplier_invoices SET status = :s, due_date = :d, supplier_invoice_number = 'F-' || arrival_number WHERE id = :id"),
      {"s": status, "d": due, "id": invoice.invoice_id},
    )
    return invoice

  async def order(self, invoice: InvoiceWorld, created: datetime, ended: str | None = "rejected", code: str = "PSU_RIGHTS_MISSING") -> UUID:
    order = await create_order(self.session, invoice, "4200")
    if ended:
      await move_order(self.session, order.id, "awaiting_signature")
      await self.session.execute(
        text("UPDATE payment_orders SET status = :s, provider_error_code = :code, provider_status_at = '2026-10-20T09:00:43Z' WHERE id = :id"),
        {"s": ended, "code": code, "id": order.id},
      )
    async with replica(self.session):  # created_at is immutable, and every order of a test's transaction is created at once
      await self.session.execute(text("UPDATE payment_orders SET created_at = :at WHERE id = :id"), {"at": created, "id": order.id})
    return order.id

  async def list(self) -> list[dict[str, Any]]:
    return await list_invoices_after_failed_payment(self.session, self.company)


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user)


@pytest.mark.asyncio
class TestListInvoicesAfterFailedPayment:
  async def test_lists_an_unpaid_invoice_whose_newest_bank_payment_the_bank_rejected_with_the_bank_reason(self, world: World) -> None:
    # The production case: two attempts, both rejected.
    invoice = await world.invoice("overdue")
    await world.order(invoice, at(20, 8, 50))
    newer = await world.order(invoice, at(20, 8, 51))
    arrival = await world.session.scalar(text("SELECT arrival_number FROM supplier_invoices WHERE id = :id"), {"id": invoice.invoice_id})
    [row] = await world.list()
    assert datetime.fromisoformat(row.pop("ended_at")) == datetime(2026, 10, 20, 9, 0, 43, tzinfo=UTC)
    assert row == {
      "payment_order_id": str(newer),
      "supplier_invoice_id": str(invoice.invoice_id),
      "payee_name": "Derome Bygg AB",
      "supplier_invoice_number": f"F-{arrival}",
      "arrival_number": arrival,
      "due_date": "2026-10-11",
      "amount": 4200,
      "currency": "SEK",
      "status": "rejected",
      "reason_code": "PSU_RIGHTS_MISSING",
    }
    assert await list_invoices_after_failed_payment(world.session, uuid4()) == []

  async def test_drops_an_invoice_paid_again_with_a_newer_payment_whatever_became_of_that_one(self, world: World) -> None:
    invoice = await world.invoice()
    await world.order(invoice, at(23))
    assert len(await world.list()) == 1
    retry = await world.order(invoice, at(24), ended=None)
    assert await world.list() == []
    await world.session.execute(text("UPDATE payment_orders SET status = 'cancelled' WHERE id = :id"), {"id": retry})
    assert await world.list() == []

  async def test_drops_an_invoice_that_is_paid_credited_or_settled_another_way(self, world: World) -> None:
    for status, ended in (("paid", "rejected"), ("credited", "failed")):
      invoice = await world.invoice()
      await world.order(invoice, at(21), ended, "FORMAT_ERROR")
      assert len(await world.list()) == 1
      await world.session.execute(text("UPDATE supplier_invoices SET status = :s WHERE id = :id"), {"s": status, "id": invoice.invoice_id})
      assert await world.list() == []

  async def test_puts_the_most_pressing_due_date_first(self, world: World) -> None:
    late = await world.invoice(due=date(2026, 11, 30))
    await world.order(late, at(20))
    soon = await world.invoice("registered", due=date(2026, 11, 2))
    await world.order(soon, at(21))
    assert [row["supplier_invoice_id"] for row in await world.list()] == [str(soon.invoice_id), str(late.invoice_id)]

  async def test_reads_nothing_more_when_no_payment_failed(self, world: World) -> None:
    async with statements(world.session) as seen:
      assert await world.list() == []
    assert len([s for s in seen if "payment_orders" in s]) == 1
    assert not any("supplier_invoices" in s for s in seen)

  async def test_raises_a_failed_read_for_the_worklist_to_soft_fail(self, world: World) -> None:
    async with failing_statement(world.session, "FROM payment_orders"):
      with pytest.raises(DBAPIError, match="boom"):
        await world.list()


class Texts:
  """The bank_payments namespace of a catalog."""

  def __init__(self, catalog: dict[str, Any]) -> None:
    self.messages: dict[str, str] = catalog["bank_payments"]
    self.translate = translator(self.messages)

  def __call__(self, key: str, values: Mapping[str, str] | None = None) -> str:
    text_: str = self.translate(key, dict(values or {}))
    return text_

  def has(self, key: str) -> bool:
    return key in self.messages


class TestFailedPaymentReasonText:
  sv = Texts(SV)

  def test_says_the_bank_reason_in_words_when_betalningar_knows_the_code(self) -> None:
    assert failed_payment_reason_text(self.sv, "rejected", "PSU_RIGHTS_MISSING") == SV["bank_payments"]["provider_PSU_RIGHTS_MISSING"]

  def test_says_what_happened_with_the_code_when_the_bank_gave_one_betalningar_does_not_know(self) -> None:
    assert failed_payment_reason_text(self.sv, "rejected", "RAW") == "Banken avvisade betalningen. Bankens kod: RAW."
    assert failed_payment_reason_text(self.sv, "failed", None) == "Banken tog inte emot betalningen."

  def test_speaks_english_to_an_english_screen(self) -> None:
    assert failed_payment_reason_text(Texts(EN), "rejected", "RAW") == "The bank rejected the payment. The bank's code: RAW."
