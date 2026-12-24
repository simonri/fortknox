"""Port of src/lib/payments/orders/__tests__/unpayable.test.ts (4), and what letting go of an order writes, over real orders: only a
confirmed cancel releases it, a closed invoice cancels it, and one that moved on is left alone."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.cash_world import hidden
from api.tests.banking.conftest import insert_cash_account
from api.tests.banking.payment_order_world import PAYMENT_ID, PRODUCT, PaymentOrderWorld
from api.tests.banking.payment_provider_fake import provider_error
from api.transactions.payments.order_release import (
  ReleaseActor,
  cancel_and_release,
  cancel_for_closed_invoice,
  end_failed_signing,
  stop_signing_orders,
  unpayable_orders,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CONFIRMED = {"outcome": "cancelled", "providerStatus": "CANC"}
PARTY: Any = {"companyId": "c"}


class World(PaymentOrderWorld):
  @property
  def actor(self) -> ReleaseActor:
    return ReleaseActor(self.user, self.log)

  async def supplier_invoice(self, status: str, remaining: int | str) -> UUID:
    supplier, invoice = uuid4(), uuid4()
    scope = {"u": self.user, "c": self.company, "s": supplier}
    await self.session.execute(text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:s, :u, :c, 'Derome Bygg AB')"), scope)
    await self.session.execute(
      text("""
        INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
                                       subtotal, vat_amount, total, remaining_amount, status)
        VALUES (:id, :u, :c, :s, floor(random() * 1000000)::int, :n, '2026-09-20', '2026-10-20', 0, 0, 737.5, :r, :status)
      """),
      {**scope, "id": invoice, "n": str(invoice)[:8], "r": Decimal(remaining), "status": status},
    )
    return invoice

  async def pays(self, order: UUID, invoice: UUID) -> None:
    """The order pays this supplier invoice instead of the skattekonto."""
    await self.change("payment_orders", order, {"purpose": "supplier_invoice", "supplier_invoice_id": invoice, "payee_source": "supplier"})

  async def signing(self, order: UUID) -> str:
    batch = (await self.row(order))["batch_id"]
    return str(await self.session.scalar(text("SELECT status FROM payment_order_batches WHERE id = :id"), {"id": batch}))


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  return World(session, company, user, await insert_cash_account(session, company), monkeypatch)


def order(id_: UUID, company: UUID, **columns: Any) -> dict[str, Any]:
  return {"id": id_, "company_id": company, "purpose": "supplier_invoice", "supplier_invoice_id": None, "amount": Decimal("737.5"), **columns}


class TestUnpayableOrders:
  @pytest.mark.parametrize("purpose", ["skattekonto", "salary"])
  async def test_never_counts_a_payment_without_an_invoice_that_could_close_under_it(self, world: World, purpose: str) -> None:
    paid, open_ = await world.supplier_invoice("paid", 0), await world.supplier_invoice("approved", "737.5")
    reduced = await world.supplier_invoice("approved", "700")
    one, two, three, gone, other = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    orders = [
      order(one, world.company, supplier_invoice_id=paid),
      order(two, world.company, supplier_invoice_id=open_),
      order(three, world.company, supplier_invoice_id=reduced),
      order(gone, world.company, supplier_invoice_id=uuid4()),
      order(other, world.company, purpose=purpose),
    ]
    assert await unpayable_orders(world.session, orders) == {one, three, gone}

  @pytest.mark.parametrize("purpose", ["skattekonto", "salary"])
  async def test_reads_no_invoice_at_all_for_payments_without_one(self, world: World, purpose: str) -> None:
    async with hidden(world.session, "supplier_invoices"):
      assert await unpayable_orders(world.session, [order(uuid4(), world.company, purpose=purpose)]) == set()


class TestCancelAndRelease:
  async def ask(self, world: World, id_: UUID, answer: Any) -> tuple[str, list[Any]]:
    bank, row = world.bank(cancel_payment=answer), await world.row(id_)
    result = await cancel_and_release(world.session, world.actor, world.company, bank, PARTY, row["batch_id"], row, "SIGNING_FAILED")
    return result, bank.calls

  async def test_a_confirmed_cancel_lets_the_order_go(self, world: World) -> None:
    id_ = await world.waiting("awaiting_signature")
    result, calls = await self.ask(world, id_, CONFIRMED)
    assert (result, calls) == ("released", [("cancel_payment", (PARTY, PAYMENT_ID, PRODUCT))])
    row = await world.row(id_)
    assert (row["status"], row["batch_id"], row["provider_payment_id"]) == ("approved", None, None)

  @pytest.mark.parametrize("answer", [{"outcome": "refused", "providerStatus": "ACTC"}, provider_error("timeout", "TIMEOUT", True)])
  async def test_an_answer_that_confirms_nothing_keeps_the_payment(self, world: World, answer: Any) -> None:
    id_ = await world.waiting("awaiting_signature")
    result, _ = await self.ask(world, id_, answer)
    row, event = await world.row(id_), (await world.events(id_))[-1]
    assert (result, row["status"], row["provider_payment_id"]) == ("kept", "submitted", PAYMENT_ID)
    assert (event["event_type"], event["detail"]["code"], event["detail"]["reason"]) == ("error", "BANK_CANCEL_NOT_CONFIRMED", "SIGNING_FAILED")

  async def test_an_order_that_moved_on_is_left_alone_and_the_bank_is_not_asked(self, world: World) -> None:
    id_ = await world.waiting("submitted")
    seen = await world.row(id_)
    await world.change("payment_orders", id_, {"status": "accepted"})
    bank = world.bank(cancel_payment=CONFIRMED)
    assert await cancel_and_release(world.session, world.actor, world.company, bank, PARTY, seen["batch_id"], seen, "X") == "moved"
    assert (bank.calls, (await world.row(id_))["status"]) == ([], "accepted")


class TestStopping:
  async def test_holds_no_lock_while_the_bank_answers_nor_after_a_cancel_it_did_not_confirm(self, world: World) -> None:
    # One open skattekonto payment per day: each order has its own.
    unsent = await world.waiting("submitted", provider_payment_id=None, requested_execution_date=date(2026, 10, 1))
    kept = await world.waiting("awaiting_signature", requested_execution_date=date(2026, 10, 2))
    gone = await world.waiting("awaiting_signature", provider_payment_id="pay-2", requested_execution_date=date(2026, 10, 5))
    batch = (await world.row(unsent))["batch_id"]
    for id_ in (kept, gone):
      await world.change("payment_orders", id_, {"batch_id": batch})
    orders = [await world.row(id_) for id_ in (unsent, kept, gone)]
    open_transactions: list[bool] = []

    async def answer(_party: Any, payment_id: str, _product: Any) -> dict[str, str]:
      open_transactions.append(world.session.in_transaction())
      return CONFIRMED if payment_id == "pay-2" else {"outcome": "refused", "providerStatus": "ACTC"}

    stopped = await stop_signing_orders(world.session, world.actor, world.company, world.bank(cancel_payment=answer), PARTY, batch, orders, "STOPPED")
    assert (stopped.kept, [r["order"]["id"] for r in stopped.released], open_transactions) == ([kept], [gone], [False, False])

  async def test_a_cancel_the_bank_did_not_confirm_is_kept_written_with_its_event(self, world: World) -> None:
    id_ = await world.waiting("awaiting_signature")
    row, bank = await world.row(id_), world.bank(cancel_payment=provider_error("timeout", "TIMEOUT", True))
    assert await cancel_and_release(world.session, world.actor, world.company, bank, PARTY, row["batch_id"], row, "SIGNING_FAILED") == "kept"
    assert not world.session.in_transaction()

  async def test_a_stopped_signing_fails_and_releases_what_was_never_sent(self, world: World) -> None:
    id_ = await world.waiting("submitted", provider_payment_id=None)
    row = await world.row(id_)
    stopped = await stop_signing_orders(world.session, world.actor, world.company, world.bank(), PARTY, row["batch_id"], [row], "STOPPED")
    status = await world.session.scalar(text("SELECT status FROM payment_order_batches WHERE id = :id"), {"id": row["batch_id"]})
    assert (stopped.released, stopped.kept, (await world.row(id_))["status"], status) == ([], [], "approved", "failed")

  async def test_only_the_attempt_the_signing_still_waits_for_ends_it(self, world: World) -> None:
    id_ = await world.waiting("submitted", signing={"status": "awaiting_signature", "provider_authorisation_id": "auth-2"})
    row, bank = await world.row(id_), world.bank(cancel_payment=CONFIRMED)

    async def end(authorisation: str) -> Any:
      signing = {"batchId": row["batch_id"], "authorisationId": authorisation}
      failure = {"reason": "SIGNING_FAILED", "detail": {"code": "AUTHORISATION_FAILED"}}
      return await end_failed_signing(world.session, world.actor, world.company, bank, PARTY, signing, [row], failure)

    assert (await end("auth-1"), bank.calls, await world.signing(id_)) == (None, [], "awaiting_signature")
    stopped = await end("auth-2")
    assert [released["providerPaymentId"] for released in stopped.released] == [PAYMENT_ID]
    assert (await world.row(id_))["status"] == "approved"


class TestCancelForClosedInvoice:
  async def closed(self, world: World, answer: Any) -> tuple[str, UUID]:
    id_ = await world.waiting("submitted")
    await world.pays(id_, await world.supplier_invoice("paid", 0))
    bank = world.bank(cancel_payment=answer)
    return await cancel_for_closed_invoice(world.session, ReleaseActor(None, world.log), bank, PARTY, await world.row(id_)), id_

  async def test_a_confirmed_cancel_cancels_the_order(self, world: World) -> None:
    result, id_ = await self.closed(world, CONFIRMED)
    assert (result, (await world.row(id_))["status"]) == ("cancelled", "cancelled")

  async def test_an_unconfirmed_one_holds_the_order_for_a_person(self, world: World) -> None:
    result, id_ = await self.closed(world, {"outcome": "refused", "providerStatus": "ACTC"})
    assert (result, (await world.row(id_))["status"], (await world.events(id_))[-1]["event_type"]) == ("held", "submitted", "cancel_requested")
