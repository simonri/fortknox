"""lib/payments/__tests__/allowance.test.ts (15) against real payment_orders and bank_payment_allowance_requests rows; the mail
provider is a spy."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.billing import service as billing_service
from api.invoices.service import OperationOutcome
from api.mailer import service as email
from api.models.user import User
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.conftest import insert_cash_account
from api.tests.banking.payments_usage_world import PaymentsMonth, bill_bank_payments
from api.transactions.payments import usage
from api.transactions.payments.allowance import (
  AllowanceActor,
  BankPaymentsAllowanceDetails,
  allowance_exceeded_message,
  bank_payments_allowance_refusal,
  request_more_bank_payments,
  swedish_month_name,
)
from api.transactions.payments.usage import BANK_PAYMENTS_SAFETY_CEILING
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def numbers(**changes: Any) -> dict[str, Any]:
  return {
    "period": "2026-10",
    "used": 10,
    "included": 10,
    "cap": 10,
    "extra_offered": False,
    "billed": False,
    "subscription_required": False,
    "subscription_starting": False,
    "unit_price_ore": 200,
    "remaining": 0,
    "requested": 1,
    **changes,
  }


def new(count: int) -> list[UUID]:
  return [uuid4() for _ in range(count)]


@pytest_asyncio.fixture
async def month(session: AsyncSession, company: UUID, user: User) -> PaymentsMonth:
  return PaymentsMonth(session, company, user.id, await insert_cash_account(session, company))


async def refusal(month: PaymentsMonth, order_ids: list[Any], period: str = "2026-10") -> OperationOutcome | None:
  return await bank_payments_allowance_refusal(month.session, month.company, order_ids, period)


async def refused(month: PaymentsMonth, order_ids: list[Any], period: str = "2026-10") -> OperationOutcome:
  outcome = await refusal(month, order_ids, period)
  assert outcome is not None
  assert (outcome.ok, outcome.code) == (False, "BANK_PAYMENTS_ALLOWANCE_EXCEEDED")
  return outcome


class TestRefusal:
  async def test_lets_a_signing_under_the_cap_and_one_that_lands_exactly_on_it_through(self, month: PaymentsMonth) -> None:
    await month.sent(5)
    assert await refusal(month, new(2)) is None
    await month.sent(3)
    assert await refusal(month, new(2)) is None

  async def test_refuses_a_signing_that_passes_the_cap_with_the_numbers_and_the_swedish_sentence(self, month: PaymentsMonth) -> None:
    await month.sent(9)
    first, second = new(2)
    outcome = await refused(month, [first, second, str(second)])
    assert outcome.details == numbers(used=9, remaining=1, requested=2)
    assert outcome.message_sv == (
      "Ni har använt 9 av 10 betalningar som ingår i oktober. Välj högst 1 betalning, eller begär fler under Inställningar, Kopplingar, Betalningar via banken."
    )

  async def test_counts_an_order_of_this_signing_that_already_reached_the_bank_once(self, month: PaymentsMonth) -> None:
    await month.sent(8)
    waiting = await month.sent(2)
    assert await refusal(month, waiting) is None
    await month.sent(1)
    assert (await refused(month, [UUID(order) for order in waiting])).details == numbers(used=9, remaining=1, requested=2)

  async def test_counts_the_months_payments_by_when_they_were_sent(self, month: PaymentsMonth) -> None:
    sent = [datetime(2026, 11, day % 5 + 1, 9, tzinfo=UTC) for day in range(10)]
    await month.orders(sent, created=datetime(2026, 10, 28, 8, tzinfo=UTC))
    assert (await refused(month, new(1), "2026-11")).details == numbers(period="2026-11")
    # October sent none of them, so it still has room.
    assert await refusal(month, new(1)) is None

  async def test_follows_the_companys_own_allowance(self, month: PaymentsMonth) -> None:
    await month.sent(30)
    await month.allow(40)
    assert await refusal(month, new(1)) is None

  async def test_an_allowance_of_0_refuses_every_payment(self, month: PaymentsMonth) -> None:
    await month.allow(0)
    assert (await refused(month, new(1))).details == numbers(used=0, included=0, cap=0)


class TestRefusalWhileExtraPaymentsAreBilled:
  async def test_stops_at_what_is_included_until_the_charge_is_open_and_says_what_more_costs_and_where_to_ask(
    self, month: PaymentsMonth, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    bill_bank_payments(monkeypatch, paying=True)
    await month.sent(10)
    outcome = await refused(month, new(1))
    assert outcome.details == numbers(extra_offered=True)
    assert outcome.message_sv == (
      "Ni har använt 10 av 10 betalningar som ingår i oktober. Fler kostar 2,00 kr st. "
      + "Begär fler under Inställningar, Kopplingar, Betalningar via banken, så öppnar vi."
    )

  async def test_lets_payments_above_what_is_included_through_once_the_charge_is_open(self, month: PaymentsMonth, monkeypatch: pytest.MonkeyPatch) -> None:
    bill_bank_payments(monkeypatch, paying=True, accepted=True)
    await month.sent(30)
    assert await refusal(month, new(2)) is None

  async def test_refuses_at_the_ceiling_and_says_it_is_the_ceiling(self, month: PaymentsMonth, monkeypatch: pytest.MonkeyPatch) -> None:
    bill_bank_payments(monkeypatch, paying=True, accepted=True)
    await month.sent(BANK_PAYMENTS_SAFETY_CEILING - 1)
    outcome = await refused(month, new(2))
    assert outcome.details == numbers(used=499, cap=500, extra_offered=True, billed=True, remaining=1, requested=2)
    assert outcome.message_sv == (
      "Ni har skickat 499 betalningar i oktober, och taket är 500 i månaden. "
      + "Välj högst 1 betalning, eller begär fler under Inställningar, Kopplingar, Betalningar via banken."
    )

  async def test_stops_a_company_without_a_subscription_accepted_or_not_and_says_one_is_needed(
    self, month: PaymentsMonth, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    bill_bank_payments(monkeypatch, accepted=True)
    await month.sent(10)
    outcome = await refused(month, new(1))
    assert outcome.details == numbers(subscription_required=True)
    assert outcome.message_sv == (
      "Ni har använt 10 av 10 betalningar som ingår i oktober. Fler kostar 2,00 kr st och kräver ett abonnemang. Starta det under Inställningar, Abonnemang."
    )

  async def test_does_not_ask_a_company_whose_subscription_waits_for_its_first_charge_to_start_one(
    self, month: PaymentsMonth, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    bill_bank_payments(monkeypatch, starting=True, accepted=True)
    await month.sent(4)
    assert (await refused(month, new(7))).message_sv == (
      "Ni har använt 4 av 10 betalningar som ingår i oktober. "
      + "Fler kostar 2,00 kr st och går att begära efter abonnemangets första dragning. Välj högst 6 betalningar."
    )
    await month.sent(6)
    outcome = await refused(month, new(1))
    assert outcome.details == numbers(subscription_starting=True)
    assert outcome.message_sv == (
      "Ni har använt 10 av 10 betalningar som ingår i oktober. Fler kostar 2,00 kr st och går att begära efter abonnemangets första dragning."
    )


class TestMessage:
  async def test_names_the_month_in_swedish_and_drops_the_choice_when_nothing_remains(self) -> None:
    assert (swedish_month_name("2026-01"), swedish_month_name("2026-12"), swedish_month_name("2026-13")) == ("januari", "december", "2026-13")
    ask = "egär fler under Inställningar, Kopplingar, Betalningar via banken."
    spent = BankPaymentsAllowanceDetails(**numbers(period="2026-11", requested=3))
    assert allowance_exceeded_message(spent) == f"Ni har använt 10 av 10 betalningar som ingår i november. B{ask}"
    some = BankPaymentsAllowanceDetails(**numbers(used=6, remaining=4, requested=5))
    assert allowance_exceeded_message(some) == f"Ni har använt 6 av 10 betalningar som ingår i oktober. Välj högst 4 betalningar, eller b{ask}"

  async def test_offers_the_choice_beside_the_subscription_and_the_request(self) -> None:
    head = "Ni har använt 6 av 10 betalningar som ingår i oktober. Fler kostar 2,00 kr st"
    some = numbers(used=6, remaining=4, requested=5)
    assert allowance_exceeded_message(BankPaymentsAllowanceDetails(**{**some, "subscription_required": True})) == (
      f"{head} och kräver ett abonnemang. Välj högst 4 betalningar, eller starta ett abonnemang under Inställningar, Abonnemang."
    )
    assert allowance_exceeded_message(BankPaymentsAllowanceDetails(**{**some, "extra_offered": True})) == (
      f"{head}. Välj högst 4 betalningar, eller begär fler under Inställningar, Kopplingar, Betalningar via banken, så öppnar vi."
    )

  async def test_writes_ore_as_swedish_kronor(self) -> None:
    # Pins the value stub of src/lib/usage/kinds.ts formatOre (RULINGS ruling 1) until billing ports it.
    assert [billing_service.format_ore(ore) for ore in (200, 5, 123_456_789, -250)] == ["2,00 kr", "0,05 kr", "1\u00a0234\u00a0567,89 kr", "\u22122,50 kr"]


class TestRequestMore:
  @pytest.fixture(autouse=True)
  def mail(self, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    service = SimpleNamespace(is_configured=lambda: True, send_email=AsyncSpy(email.SendEmailResult(success=True, message_id="m-1")))
    monkeypatch.setattr(email, "_email_service", service)
    return service

  @staticmethod
  async def ask(month: PaymentsMonth, wanted: int, message: str | None = None, address: str | None = "anna@bygg.se") -> OperationOutcome:
    actor = AllowanceActor(company_id=month.company, user_id=month.user_id, email=address, log=MagicMock())
    return await request_more_bank_payments(month.session, actor, monthly_payments_wanted=wanted, message=message)

  @staticmethod
  async def requests(month: PaymentsMonth) -> list[dict[str, Any]]:
    rows = await month.session.execute(
      text("SELECT id::text AS id, company_id, requested_by, monthly_payments_wanted, message FROM bank_payment_allowance_requests")
    )
    return [dict(row) for row in rows.mappings()]

  @staticmethod
  async def requested(month: PaymentsMonth, ago: timedelta, handled: bool = False) -> None:
    await month.session.execute(
      text("INSERT INTO bank_payment_allowance_requests (company_id, requested_by, created_at, handled_at) VALUES (:c, :u, :at, :handled)"),
      {"c": month.company, "u": month.user_id, "at": datetime.now(UTC) - ago, "handled": datetime.now(UTC) if handled else None},
    )

  async def test_stores_the_request_and_mails_support_with_the_company_the_requester_the_month_and_what_is_wanted(
    self, month: PaymentsMonth, mail: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(usage, "current_usage_period", lambda: "2026-10")
    await month.session.execute(text("UPDATE companies SET name = 'Bygg AB', org_number = '556677-8899' WHERE id = :c"), {"c": month.company})
    await month.sent(10)
    # Only an open request younger than a day stops a new one.
    await self.requested(month, timedelta(hours=25))
    await self.requested(month, timedelta(hours=1), handled=True)
    before = {row["id"] for row in await self.requests(month)}
    outcome = await self.ask(month, 40, "Vi betalar <många> leverantörer")
    assert (outcome.ok, outcome.created) == (True, True)
    [row] = [row for row in await self.requests(month) if row["id"] not in before]
    assert row == {
      "id": outcome.data["request_id"],
      "company_id": month.company,
      "requested_by": month.user_id,
      "monthly_payments_wanted": 40,
      "message": "Vi betalar <många> leverantörer",
    }
    [options] = mail.send_email.last
    assert options.reply_to == "anna@bygg.se"
    assert "Bygg AB" in options.subject
    for part in ("Bygg AB", "556677-8899", "anna@bygg.se", "Använt 2026-10: 10 av 10", "Önskat per månad: 40", "Vi betalar <många> leverantörer"):
      assert part in options.text
    assert "&lt;många&gt;" in options.html
    assert "<många>" not in options.html

  async def test_says_how_to_open_the_charge_while_bank_payments_are_billed(
    self, month: PaymentsMonth, mail: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    bill_bank_payments(monkeypatch, paying=True)
    assert (await self.ask(month, 40)).ok
    assert f"values ('{month.company}', 'bank_payment', 200, 10, '<din user id>');" in mail.send_email.last[0].text

  async def test_refuses_a_second_request_while_an_unanswered_one_is_younger_than_a_day_and_sends_nothing(
    self, month: PaymentsMonth, mail: SimpleNamespace
  ) -> None:
    await self.requested(month, timedelta(hours=2))
    outcome = await self.ask(month, 40)
    assert (outcome.ok, outcome.code) == (False, "BANK_PAYMENTS_ALLOWANCE_REQUEST_OPEN")
    assert list(outcome.details) == ["requested_at"]
    assert len(await self.requests(month)) == 1
    assert mail.send_email.calls == []

  async def test_removes_the_request_again_when_the_mail_is_not_sent(self, month: PaymentsMonth, mail: SimpleNamespace) -> None:
    mail.send_email.answer = email.SendEmailResult(success=False, error="provider down")
    outcome = await self.ask(month, 20, address=None)
    assert (outcome.ok, outcome.code) == (False, "BANK_PAYMENTS_ALLOWANCE_REQUEST_NOT_SENT")
    assert len(mail.send_email.calls) == 1
    assert await self.requests(month) == []

  async def test_writes_nothing_when_no_mail_can_be_sent_at_all(self, month: PaymentsMonth, mail: SimpleNamespace) -> None:
    mail.is_configured = lambda: False
    outcome = await self.ask(month, 20, address=None)
    assert (outcome.ok, outcome.code) == (False, "BANK_PAYMENTS_ALLOWANCE_REQUEST_NOT_SENT")
    assert await self.requests(month) == []
    assert mail.send_email.calls == []
