"""Port of src/lib/payments/orders/__tests__/skattekonto-day.test.ts: the day a skattekonto payment goes out, the payments made towards a due
date, and which of them pays a declaration. The TS queued the orders; here they are rows, so the days and statuses the read leaves out are
rows it does not return."""

from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.payment_signing_world import TAX, SigningWorld, signing_world
from api.transactions.payments.order_skattekonto_day import (
  is_skattekonto_day_in_payment,
  is_skattekonto_payment_signed,
  read_skattekonto_payments_towards,
  skattekonto_payment_day_for,
  skattekonto_payment_pays_declaration,
)
from api.transactions.payments.order_status import PAYMENT_ORDER_STATUSES, UNANSWERED_SIGNING_MINUTES
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 11, 24, 20, 10, tzinfo=UTC)
DUE = "2026-12-14"
DAY_BEFORE = date(2026, 12, 11)
"""Monday 14 December 2026: the banking day before is the Friday."""


def open_signing(minutes: float) -> dict[str, Any]:
  """A signing nobody finished, started `minutes` before NOW."""
  return {"status": "awaiting_signature", "signing_started_at": NOW - timedelta(minutes=minutes)}


def finished_signing(minutes: float) -> dict[str, Any]:
  """A signing whose BankID finished `minutes` before NOW (the bank may still be confirming it)."""
  return {"status": "signed", "signing_started_at": NOW - timedelta(minutes=minutes)}


class TestSkattekontoPaymentDayFor:
  def test_is_the_banking_day_before_the_due_date(self) -> None:
    assert skattekonto_payment_day_for(DUE, "2026-11-24") == "2026-12-11"

  def test_is_never_before_the_earliest_day_the_bank_takes(self) -> None:
    # Due tomorrow: the bank takes nothing earlier than tomorrow.
    assert skattekonto_payment_day_for("2026-11-26", "2026-11-25") == "2026-11-26"


class TestIsSkattekontoDayInPayment:
  def test_is_false_for_an_order_nobody_signed_yet(self) -> None:
    assert not is_skattekonto_day_in_payment({"status": "draft", "batch_id": None})
    assert not is_skattekonto_day_in_payment({"status": "approved", "batch_id": None})

  def test_is_true_once_the_order_is_claimed_for_signing_signed_or_at_the_bank(self) -> None:
    assert is_skattekonto_day_in_payment({"status": "approved", "batch_id": "batch-1"})
    for status in ("submitted", "awaiting_signature", "awaiting_second_signer", "accepted"):
      assert is_skattekonto_day_in_payment({"status": status, "batch_id": None})


@pytest.mark.asyncio
class TestReadSkattekontoPaymentsTowards:
  @pytest_asyncio.fixture
  async def world(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> SigningWorld:
    return await signing_world(session, company, user, monkeypatch)

  async def at_bank(self, world: SigningWorld, order_status: str, day: date, payment: str, **batch: Any) -> UUID:
    executed = {"executed_at": NOW} if order_status == "executed" else {}
    order = {**TAX, "status": order_status, "requested_execution_date": day, "provider_payment_id": payment, **executed}
    _, (id_,) = await world.signing(order, **batch)
    return id_

  async def test_reads_from_the_banking_day_before_the_due_date_through_the_due_date_earliest_first(self, world: SigningWorld) -> None:
    accepted = await self.at_bank(world, "accepted", date(2026, 12, 14), "pay-a", status="signed", signing_started_at=NOW)
    await world.order(**TAX, status="draft", requested_execution_date=DAY_BEFORE)
    executed = await self.at_bank(world, "executed", DAY_BEFORE, "pay-b")
    # Outside the days, another purpose, and orders that pay nothing: never read.
    await self.at_bank(world, "accepted", date(2026, 12, 10), "pay-c")
    await self.at_bank(world, "accepted", date(2026, 12, 15), "pay-d")
    await world.order(status="accepted", requested_execution_date=DAY_BEFORE, provider="open_payments", provider_payment_id="pay-e", submitted_at=NOW)
    for n, status in enumerate(("cancelled", "failed", "rejected")):
      await self.at_bank(world, status, DAY_BEFORE, f"pay-f{n}")
    found = await read_skattekonto_payments_towards(world.session, world.company, DUE)
    assert [(o["id"], o["requested_execution_date"]) for o in found] == [(executed, "2026-12-11"), (accepted, "2026-12-14")]
    # The signing is read with the order, as Hem's cover rule reads it.
    assert found[1]["signing"] == {"status": "signed", "signing_started_at": NOW}

  async def test_answers_nothing_for_a_draft_or_an_approved_order_nobody_claimed_for_signing(self, world: SigningWorld) -> None:
    await world.order(**TAX, status="draft", requested_execution_date=DAY_BEFORE)
    await world.order(**TAX, requested_execution_date=date(2026, 12, 14))
    assert await read_skattekonto_payments_towards(world.session, world.company, DUE) == []

  async def test_keeps_an_order_that_reached_the_bank_unsigned_it_is_shown_though_it_pays_nothing(self, world: SigningWorld) -> None:
    await self.at_bank(world, "submitted", DAY_BEFORE, "pay-a")
    [found] = await read_skattekonto_payments_towards(world.session, world.company, DUE)
    assert found["status"] == "submitted"
    assert not is_skattekonto_payment_signed(found, NOW)


class TestIsSkattekontoPaymentSigned:
  def signed(self, status: str, signing: Mapping[str, Any] | None = None) -> bool:
    return is_skattekonto_payment_signed({"status": status, "signing": signing}, NOW)

  def test_is_true_for_an_executed_order_and_for_one_signed_at_the_bank(self) -> None:
    assert all(self.signed(status) for status in ("awaiting_second_signer", "accepted", "executed"))

  def test_counts_a_payment_waiting_for_its_bankid_while_that_signing_can_still_finish_or_once_it_finished(self) -> None:
    assert self.signed("awaiting_signature", open_signing(5))
    # The BankID finalised and the bank is still confirming it, at any age.
    assert self.signed("awaiting_signature", finished_signing(8 * 24 * 60))

  def test_does_not_count_a_bankid_nobody_finished_once_it_can_no_longer_finish_nor_one_with_no_signing_known(self) -> None:
    # Abandoned, and the status sync could not read the bank to move it on.
    assert not self.signed("awaiting_signature", open_signing(UNANSWERED_SIGNING_MINUTES))
    assert not self.signed("awaiting_signature", open_signing(2 * 24 * 60))
    assert not self.signed("awaiting_signature")

  def test_is_false_for_every_other_status_whatever_its_signing(self) -> None:
    others = [s for s in PAYMENT_ORDER_STATUSES if s not in ("awaiting_signature", "awaiting_second_signer", "accepted", "executed")]
    assert others == ["draft", "approved", "submitted", "rejected", "cancelled", "failed"]
    assert not any(self.signed(status, signing) for status in others for signing in (None, open_signing(1)))


class TestSkattekontoPaymentPaysDeclaration:
  def pays(self, amount: str, declared: str, status: str = "accepted", signing: Mapping[str, Any] | None = None) -> bool:
    return skattekonto_payment_pays_declaration({"status": status, "amount": Decimal(amount), "signing": signing}, Decimal(declared), NOW)

  def test_is_true_for_a_signed_payment_of_exactly_the_declared_amount_to_the_ore(self) -> None:
    assert self.pays("24568", "24568")
    assert self.pays("1234.56", "1234.56")

  def test_is_true_for_every_signed_or_executed_status(self) -> None:
    assert all(self.pays("24568.00", "24568", status) for status in ("awaiting_second_signer", "accepted", "executed"))
    assert self.pays("24568.00", "24568", "awaiting_signature", open_signing(5))

  def test_is_false_for_the_exact_amount_unsigned(self) -> None:
    assert not self.pays("24568.00", "24568", "submitted")
    assert not self.pays("24568.00", "24568", "approved")
    assert not self.pays("24568.00", "24568", "awaiting_signature", open_signing(UNANSWERED_SIGNING_MINUTES + 30))

  def test_is_false_for_a_larger_payment_it_may_be_another_declaration_due_the_same_day(self) -> None:
    assert not self.pays("60000", "24568")

  def test_is_false_for_a_smaller_payment_and_for_a_declaration_asking_for_nothing(self) -> None:
    assert not self.pays("24567.99", "24568")
    assert not self.pays("0", "0")
