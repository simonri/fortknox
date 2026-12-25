"""Port of the approvePaymentOrders half of src/lib/payments/orders/__tests__/prepare-lifecycle.test.ts (8 of its 29; the
preparePaymentOrders cases come with prepare.ts), and what a cancel's dry run and a returned approval do, over real orders and the
lifecycle trigger."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account, refuse
from api.tests.banking.payment_order_seed import insert_order
from api.tests.banking.payment_order_world import PaymentOrderWorld, minutes_ago
from api.tests.fixtures.payment_orders import InvoiceWorld, create_order, insert_supplier_payment, seed_supplier_invoice
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_user
from api.transactions.payments.order_lifecycle import approve_payment_orders, resolve_payment_order, unapprove_payment_orders
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class World(PaymentOrderWorld):
  invoices = 0

  async def draft(self, check: str, day: str = "2026-10-12") -> tuple[UUID, InvoiceWorld]:
    """A draft that pays a supplier invoice of its own."""
    await self.session.execute(text("UPDATE cash_accounts SET ledger_account = :l WHERE ledger_account = '1930'"), {"l": f"194{self.invoices}"})
    self.invoices += 1
    invoice = await seed_supplier_invoice(self.session, "737.5", Seeded(company_id=self.company, user_id=self.user, fiscal_period_id=uuid4()))
    order = (await create_order(self.session, invoice, "737.5")).id
    await self.change("payment_orders", order, {"payee_check": check, "requested_execution_date": date.fromisoformat(day)})
    return order, invoice

  async def tax(self, day: int, status: str = "draft") -> UUID:
    return UUID(await insert_order(self.session, self.company, self.user, self.account, day=day, status=status))

  async def approve(self, *orders: UUID, **input_: Any) -> Any:
    return await approve_payment_orders(self.ctx, {"orderIds": [str(o) for o in orders], "today": "2026-10-09", **input_})

  async def state(self, order: UUID) -> tuple[str, str]:
    row = await self.row(order)
    return row["status"], row["requested_execution_date"].isoformat()

  async def approved_detail(self, order: UUID) -> dict[str, Any]:
    event = (await self.events(order))[-1]
    assert (event["event_type"], event["from_status"], event["to_status"], event["actor_user_id"]) == ("approved", "draft", "approved", self.user)
    return event["detail"]


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  return World(session, company, user, await insert_cash_account(session, company, ledger_account="1920"), monkeypatch)


class TestApprovePaymentOrders:
  async def test_requires_each_invoice_with_a_changed_or_new_account_to_be_confirmed_one_by_one(self, world: World) -> None:
    (changed, a), (new, b), (known, _) = await world.draft("changed"), await world.draft("new"), await world.draft("known")
    # Confirming one invoice does not confirm the other.
    outcome = await world.approve(changed, new, known, confirmedPayeeInvoiceIds=[str(a.invoice_id)])
    assert (outcome.ok, outcome.code) == (False, "PAYMENT_ORDERS_PAYEE_CONFIRMATION_REQUIRED")
    assert outcome.details == {"orders": [{"id": str(new), "supplier_invoice_id": str(b.invoice_id), "payee_check": "new"}]}
    assert [(await world.state(o))[0] for o in (changed, new, known)] == ["draft"] * 3

  async def test_approves_drafts_with_a_compare_and_set_and_records_which_account_was_confirmed(self, world: World) -> None:
    order, invoice = await world.draft("changed")
    outcome = await world.approve(order, confirmedPayeeInvoiceIds=[str(invoice.invoice_id)])
    assert (outcome.ok, outcome.data) == (True, {"approved": [str(order)]})
    row = await world.row(order)
    assert (row["status"], row["approved_by"], row["approved_at"] is not None) == ("approved", world.user, True)
    assert await world.approved_detail(order) == {"confirmed_payee": "changed"}

  async def test_moves_a_draft_dated_on_a_weekend_to_the_next_banking_day_as_it_approves_and_says_so(self, world: World) -> None:
    order, _ = await world.draft("known", "2026-10-10")
    assert (await world.approve(order, today="2026-10-11")).ok
    assert await world.state(order) == ("approved", "2026-10-12")
    assert await world.approved_detail(order) == {"date_moved_from": "2026-10-10", "date_moved_to": "2026-10-12"}

  async def test_moves_a_draft_dated_today_to_the_next_banking_day_as_it_approves_the_bank_never_takes_today(self, world: World) -> None:
    order, _ = await world.draft("known", "2026-10-12")
    assert (await world.approve(order, today="2026-10-12")).ok
    assert await world.state(order) == ("approved", "2026-10-13")
    assert await world.approved_detail(order) == {"date_moved_from": "2026-10-12", "date_moved_to": "2026-10-13"}

  async def test_refuses_orders_that_are_no_longer_drafts(self, world: World) -> None:
    order = await world.waiting()
    outcome = await world.approve(order)
    assert (outcome.code, outcome.details) == ("PAYMENT_ORDERS_WRONG_STATUS", {"orders": [{"id": str(order), "status": "submitted"}]})

  # crm#1485: one open skattekonto order per execution day. A stale draft whose new day already has one is refused with a 409, never a 500.
  async def test_refuses_a_stale_skattekonto_draft_whose_next_banking_day_already_has_an_open_skattekonto_payment(self, world: World) -> None:
    stale, held = await world.tax(9), await world.tax(12, "approved")
    outcome = await world.approve(stale, today="2026-10-11")
    assert (outcome.ok, outcome.code) == (False, "SKATTEKONTO_PAYMENT_DAY_TAKEN")
    assert outcome.details == {
      "payment_order_id": str(stale),
      "requested_execution_date": "2026-10-12",
      "existing_payment_order_id": str(held),
      "existing_status": "approved",
    }
    assert await world.state(stale) == ("draft", "2026-10-09")

  async def test_refuses_two_stale_drafts_of_one_selection_that_would_share_a_day(self, world: World) -> None:
    first, second = await world.tax(8), await world.tax(9)
    outcome = await world.approve(first, second, today="2026-10-11")
    assert outcome.code == "SKATTEKONTO_PAYMENT_DAY_TAKEN"
    assert {outcome.details["payment_order_id"], outcome.details["existing_payment_order_id"]} == {str(first), str(second)}
    assert outcome.details["existing_status"] == "draft"

  async def test_refuses_not_raises_when_another_order_takes_the_day_between_the_check_and_the_move(self, world: World) -> None:
    stale = await world.tax(9)
    async with refuse(world.session, "payment_orders", message="duplicate key value", errcode="23505"):
      outcome = await world.approve(stale, today="2026-10-11")
    assert (outcome.ok, outcome.code) == (False, "SKATTEKONTO_PAYMENT_DAY_TAKEN")
    assert outcome.details == {"payment_order_id": str(stale), "requested_execution_date": "2026-10-12"}
    assert await world.state(stale) == ("draft", "2026-10-09")

  async def test_moves_a_stale_skattekonto_draft_onto_a_free_banking_day_and_approves_it(self, world: World) -> None:
    stale = await world.tax(9)
    outcome = await world.approve(stale, today="2026-10-11")
    assert (outcome.ok, outcome.data) == (True, {"approved": [str(stale)]})
    assert await world.state(stale) == ("approved", "2026-10-12")


class TestTheOtherSteps:
  """Read off the source: no case of the TS library suites covers these."""

  async def test_unapproves_what_is_approved_and_says_when_a_selection_held_more(self, world: World) -> None:
    approved, draft = await world.tax(13, "approved"), await world.tax(14)
    outcome = await unapprove_payment_orders(world.ctx, {"orderIds": [str(approved), str(draft)]})
    assert (outcome.ok, outcome.code, outcome.details) == (False, "PAYMENT_ORDERS_WRONG_STATUS", {"unapproved": [str(approved)]})
    assert (await world.row(approved))["status"] == "draft"
    assert (await world.events(approved))[-1]["event_type"] == "unapproved"
    assert (await unapprove_payment_orders(world.ctx, {"orderIds": []})).code == "PAYMENT_ORDERS_EMPTY_SELECTION"

  async def test_a_cancels_dry_run_says_whether_the_bank_is_asked_and_asks_nobody(self, world: World) -> None:
    bank, draft, sent = world.bank(), await world.tax(13), await world.waiting()
    for order, status, at_bank in ((draft, "draft", False), (sent, "submitted", True)):
      outcome = await world.cancel(order, dryRun=True)
      assert (outcome.ok, outcome.dry_run) == (True, True)
      assert outcome.preview == {"payment_order_id": str(order), "status": status, "at_bank": at_bank, "bank_asked": at_bank}
      assert (await world.row(order))["status"] == status
    assert bank.calls == []

  async def test_a_cancel_the_bank_confirmed_is_tried_once_more_then_logged_with_the_payment(self, world: World) -> None:
    world.bank(cancel_payment={"outcome": "cancelled", "providerStatus": "CANC"})
    order = await world.waiting()
    await world.session.execute(text("UPDATE companies SET org_number = '5566778899' WHERE id = :c"), {"c": world.company})
    async with refuse(world.session, "payment_orders"):
      with pytest.raises(Exception, match="boom"):
        await world.cancel(order)
    [line] = world.log.lines
    assert (line["level"], line["msg"], line["message"]) == ("error", "bank cancelled a payment but its order could not be cancelled", "boom")

  async def test_a_person_resolves_an_order_only_with_a_write_role_and_the_payment_that_booked_it(self, world: World) -> None:
    """resolve_payment_order without the claim its integrity tests start from (tests/integrity/test_pg_payment_orders.py)."""
    order, invoice = await world.draft("known")
    sent = {"status": "submitted", "provider": "open_payments", "outcome_unknown_at": minutes_ago(5), "submitted_at": minutes_ago(9)}
    await world.change("payment_orders", order, sent)

    async def resolve(resolution: str, payment: UUID | None = None, user_id: UUID = world.user) -> dict[str, Any]:
      return await resolve_payment_order(world.session, world.company, order, resolution, user_id, None, payment)

    viewer = await insert_user(world.session)
    await insert_company_member(world.session, world.company, viewer, "viewer")
    with pytest.raises(DBAPIError, match="no write role"):
      await resolve("not_at_bank", user_id=viewer)
    assert (await resolve("paid"))["code"] == "invalid_payload"
    assert (await resolve("paid", uuid4()))["code"] == "payment_not_found"
    wrong = await insert_supplier_payment(world.session, invoice, "500", None)
    assert (await resolve("paid", wrong))["code"] == "payment_mismatch"
    assert (await world.row(order))["status"] == "submitted"
    paid = await insert_supplier_payment(world.session, invoice, "737.5", None)
    assert await resolve("paid", paid) == {"ok": True, "status": "executed"}
    row = await world.row(order)
    assert (row["status"], row["supplier_invoice_payment_id"], row["outcome_unknown_at"]) == ("executed", paid, None)
    event = (await world.events(order))[-1]
    assert (event["event_type"], event["actor_user_id"]) == ("matched", world.user)
    assert event["detail"] == {"supplier_invoice_payment_id": str(paid), "transaction_id": None, "by": "person", "resolution": "paid"}
    assert (await resolve("not_at_bank"))["code"] == "not_resolvable"
