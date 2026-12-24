"""Port of src/lib/payments/orders/__tests__/unsigned-payments.test.ts (13) and events.test.ts (2): the payments that wait for a person, and
the event log that never fails its caller."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.ingest_world import failing_statement
from api.tests.banking.payment_signing_world import TAX, SigningWorld, signing_world
from api.tests.fixtures.pg import insert_company
from api.transactions.payments import order_events
from api.transactions.payments.order_events import log_payment_order_events
from api.transactions.payments.order_status import PAYMENT_ORDER_STATUSES, UNSIGNED_PAYMENT_ORDER_STATUSES, is_open_payment_order, payment_order_waits_for
from api.transactions.payments.order_unsigned_payments import read_unsigned_payments, summarize_unsigned_payments
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


def order(status: str, amount: str, day: str, currency: str = "SEK") -> dict[str, Any]:
  return {"status": status, "amount": Decimal(amount), "currency": currency, "requested_execution_date": date.fromisoformat(day)}


def due(count: int, to_approve: int, next_date: str, amount: str | None, currency: str | None = "SEK") -> dict[str, Any]:
  total = Decimal(amount) if amount else None
  return {"count": count, "to_approve": to_approve, "next_date": next_date, "amount": total, "currency": currency if amount else None}


class TestPaymentOrderWaitsFor:
  """What an order waits for from a person (crm#1925)."""

  def test_a_prepared_order_waits_for_its_approval_an_approved_one_for_its_bankid_signature(self) -> None:
    assert payment_order_waits_for({"status": "draft"}) == "approval"
    assert payment_order_waits_for({"status": "approved"}) == "signature"

  @pytest.mark.parametrize("status", ["submitted", "awaiting_signature", "awaiting_second_signer", "accepted", "executed", "rejected", "cancelled", "failed"])
  def test_nothing_once_the_order_has_gone_to_the_bank_and_nothing_when_it_is_closed(self, status: str) -> None:
    assert payment_order_waits_for({"status": status}) is None

  def test_the_status_list_a_read_filters_on_is_the_same_rule_for_every_status_the_table_allows(self) -> None:
    waiting = tuple(status for status in PAYMENT_ORDER_STATUSES if payment_order_waits_for({"status": status}) is not None)
    assert waiting == UNSIGNED_PAYMENT_ORDER_STATUSES

  def test_an_order_that_waits_is_open_all_the_same_it_covers_its_invoice(self) -> None:
    assert all(is_open_payment_order({"status": status}) for status in UNSIGNED_PAYMENT_ORDER_STATUSES)


class TestSummarizeUnsignedPayments:
  """The facts of the Att göra row."""

  def test_says_nothing_when_no_payment_waits(self) -> None:
    assert summarize_unsigned_payments([]) is None
    assert summarize_unsigned_payments([order("accepted", "1250", "2026-11-20"), order("cancelled", "400", "2026-11-18")]) is None

  def test_counts_the_ones_to_approve_and_the_ones_to_sign_with_the_earliest_payment_day_and_their_sum(self) -> None:
    rows = [order("draft", "12500.00", "2026-11-27"), order("draft", "3999.50", "2026-11-20"), order("approved", "800.25", "2026-11-24")]
    assert summarize_unsigned_payments(rows) == due(3, 2, "2026-11-20", "17299.75")

  def test_has_nothing_to_approve_when_every_payment_is_approved_already(self) -> None:
    rows = [order("approved", "100", "2026-11-20"), order("approved", "200", "2026-11-19")]
    assert summarize_unsigned_payments(rows) == due(2, 0, "2026-11-19", "300")

  def test_sums_to_the_ore(self) -> None:
    rows = [order("draft", "0.1", "2026-11-20"), order("draft", "0.2", "2026-11-20")]
    assert summarize_unsigned_payments(rows) == due(2, 2, "2026-11-20", "0.30")

  def test_gives_no_sum_across_currencies_and_still_counts_every_payment(self) -> None:
    rows = [order("draft", "100", "2026-11-20"), order("approved", "50", "2026-11-21", "EUR")]
    assert summarize_unsigned_payments(rows) == due(2, 1, "2026-11-20", None)

  def test_leaves_out_an_order_of_any_other_status_that_a_caller_passes_along(self) -> None:
    rows = [order("draft", "100", "2026-11-25"), order("submitted", "900", "2026-11-01")]
    assert summarize_unsigned_payments(rows) == due(1, 1, "2026-11-25", "100")


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> SigningWorld:
  return await signing_world(session, company, user, monkeypatch)


@pytest.mark.asyncio
class TestReadUnsignedPayments:
  async def test_reads_the_companys_draft_and_approved_orders_of_every_purpose(self, world: SigningWorld, user: User) -> None:
    await world.order(status="draft", amount=1500, requested_execution_date=date(2026, 11, 20))
    await world.order(**{**TAX, "status": "approved", "amount": 500, "requested_execution_date": date(2026, 11, 18)})
    await world.order(status="accepted", amount=900, provider="open_payments", provider_payment_id="pay-1", requested_execution_date=date(2026, 11, 1))
    assert await read_unsigned_payments(world.session, world.company) == due(2, 1, "2026-11-18", "2000")
    assert await read_unsigned_payments(world.session, await insert_company(world.session, user.id)) is None

  async def test_answers_none_when_nothing_waits(self, world: SigningWorld) -> None:
    assert await read_unsigned_payments(world.session, world.company) is None

  async def test_raises_on_a_failed_read_for_the_worklist_to_soft_fail(self, world: SigningWorld) -> None:
    async with failing_statement(world.session, "FROM payment_orders"):
      with pytest.raises(DBAPIError, match="boom"):
        await read_unsigned_payments(world.session, world.company)
    assert await world.session.scalar(text("SELECT 1")) == 1


@pytest.mark.asyncio
class TestLogPaymentOrderEvents:
  async def event(self, world: SigningWorld) -> dict[str, Any]:
    batch, [order_id] = await world.signing({})
    detail = {"provider_payment_id": "pay-1"}
    return {"company_id": world.company, "payment_order_id": order_id, "batch_id": batch, "event_type": "status_changed", "detail": detail}

  async def test_tries_a_failed_insert_once_more_before_giving_up(self, world: SigningWorld) -> None:
    event, real, tries = await self.event(world), order_events.record_payment_order_events, []

    async def flaky(session: AsyncSession, events: Any) -> bool:
      tries.append(events)
      return len(tries) > 1 and await real(session, events)

    world.monkeypatch.setattr(order_events, "record_payment_order_events", flaky)
    assert await log_payment_order_events(world.session, [event], world.log) is True
    assert len(tries) == 2
    assert await world.named(event["payment_order_id"], "status_changed") == [{"provider_payment_id": "pay-1"}]
    assert world.logged("payment order events could not be recorded") == []

  async def test_puts_events_it_could_not_write_in_the_error_log_with_their_ids_never_raising(self, world: SigningWorld) -> None:
    event = {**await self.event(world), "from_status": "no such status"}
    await world.session.execute(text("ALTER TABLE payment_order_events ADD CONSTRAINT no_events CHECK (from_status <> 'no such status') NOT VALID"))
    assert await log_payment_order_events(world.session, [event], world.log) is False
    [line] = world.logged("payment order events could not be recorded")
    assert line["level"] == "error"
    assert line["events"] == [
      {
        "companyId": world.company,
        "orderId": event["payment_order_id"],
        "batchId": event["batch_id"],
        "type": "status_changed",
        "detail": {"provider_payment_id": "pay-1"},
      }
    ]
    assert await world.named(event["payment_order_id"], "status_changed") == []
