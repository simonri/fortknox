"""lib/payments/__tests__/usage.test.ts (13 of 14; the missing table before a migration cannot happen here: the schema is
migrated before the code runs) and usage-packs.test.ts (5), against real payment_orders rows."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.billing import service as billing_service
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account
from api.tests.banking.payments_usage_world import PaymentsMonth, bill_bank_payments
from api.transactions.payments.allowance import bank_payments_allowance_refusal
from api.transactions.payments.usage import (
  BANK_ACCOUNTS_INCLUDED_PER_MONTH,
  BANK_PAYMENTS_INCLUDED_PER_MONTH,
  BANK_PAYMENTS_PER_PACK,
  BANK_PAYMENTS_SAFETY_CEILING,
  BankPaymentsAllowance,
  allowance_of,
  get_bank_payments_usage,
  is_usage_period,
  read_bank_payments_allowance,
  read_bank_payments_month,
  usage_period_bounds,
)
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def month(session: AsyncSession, company: UUID, user: User) -> PaymentsMonth:
  return PaymentsMonth(session, company, user.id, await insert_cash_account(session, company))


async def usage(month: PaymentsMonth, in_period: str = "2026-10", **expected: object) -> None:
  answer = await get_bank_payments_usage(month.session, month.company, in_period)
  assert {key: answer[key] for key in expected} == expected


class TestUsagePeriod:
  @pytest.mark.parametrize(
    ("period", "start", "end"),
    [
      ("2026-10", datetime(2026, 9, 30, 22, tzinfo=UTC), datetime(2026, 10, 31, 23, tzinfo=UTC)),
      ("2026-12", datetime(2026, 11, 30, 23, tzinfo=UTC), datetime(2026, 12, 31, 23, tzinfo=UTC)),
      ("2026-07", datetime(2026, 6, 30, 22, tzinfo=UTC), datetime(2026, 7, 31, 22, tzinfo=UTC)),
    ],
  )
  async def test_spans_the_month_in_stockholm_time_across_the_summer_time_change(self, period: str, start: datetime, end: datetime) -> None:
    assert usage_period_bounds(period) == (start, end)

  async def test_accepts_only_a_year_and_a_month(self) -> None:
    assert [is_usage_period(value) for value in ("2026-10", "2026-13", "2026-10-01", None)] == [True, False, False, False]


class TestBilled:
  async def test_offers_more_and_keeps_the_stop_at_what_is_included_until_the_charge_is_open(
    self, month: PaymentsMonth, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    bill_bank_payments(monkeypatch, paying=True)
    await month.sent(10)
    await usage(
      month,
      included_payments=10,
      cap_payments=10,
      extra_offered=True,
      billed_above_included=False,
      subscription_required=False,
      remaining_payments=0,
    )

  async def test_offers_nothing_more_without_a_subscription_and_says_one_is_needed(self, month: PaymentsMonth, monkeypatch: pytest.MonkeyPatch) -> None:
    bill_bank_payments(monkeypatch)
    await month.sent(10)
    await usage(month, cap_payments=10, extra_offered=False, billed_above_included=False, subscription_required=True, remaining_payments=0)

  async def test_does_not_ask_a_company_whose_subscription_waits_for_its_first_charge_to_start_one(
    self, month: PaymentsMonth, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    bill_bank_payments(monkeypatch, starting=True)
    await month.sent(10)
    await usage(
      month,
      cap_payments=10,
      extra_offered=False,
      billed_above_included=False,
      subscription_required=False,
      subscription_starting=True,
      remaining_payments=0,
    )

  async def test_moves_the_stop_to_the_safety_ceiling_and_names_the_unit_price_once_the_charge_is_open(
    self, month: PaymentsMonth, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    bill_bank_payments(monkeypatch, paying=True, accepted=True)
    await month.sent(14)
    await usage(
      month,
      payments_sent=14,
      included_payments=10,
      cap_payments=BANK_PAYMENTS_SAFETY_CEILING,
      extra_offered=True,
      billed_above_included=True,
      unit_price_ore=200,
      remaining_payments=BANK_PAYMENTS_SAFETY_CEILING - 14,
      extra_payments=4,
    )


class TestCounted:
  async def test_counts_the_payments_that_reached_the_provider_and_the_accounts_they_left_from(
    self, month: PaymentsMonth, session: AsyncSession, company: UUID
  ) -> None:
    second = await insert_cash_account(session, company, ledger_account="1931")
    await month.sent(2)
    await month.order(account=second)
    # The edges of October in Stockholm: 22:00 UTC the day before is inside, 23:00 UTC on the last day is outside.
    await month.orders([datetime(2026, 9, 30, 21, 59, tzinfo=UTC), datetime(2026, 10, 31, 23, tzinfo=UTC)])
    # A claim whose payment never reached the provider.
    await month.order(reached=False)
    assert await get_bank_payments_usage(session, company, "2026-10") == {
      "period": "2026-10",
      "payments_sent": 3,
      "accounts_used": 2,
      "included_payments": 10,
      "included_accounts": 2,
      "cap_payments": 10,
      "extra_offered": False,
      "billed_above_included": False,
      "subscription_required": False,
      "subscription_starting": False,
      "unit_price_ore": 200,
      "remaining_payments": 7,
      "extra_payments": 0,
      "extra_accounts": 0,
    }
    assert BANK_PAYMENTS_INCLUDED_PER_MONTH == billing_service.USAGE_PRICES["bank_payment"].included_per_month == 10
    assert BANK_ACCOUNTS_INCLUDED_PER_MONTH == billing_service.USAGE_PRICES["bank_account"].included_per_month == 2

  async def test_does_not_count_a_payment_the_bank_refused_or_that_was_never_signed(self, month: PaymentsMonth, session: AsyncSession, company: UUID) -> None:
    second = await insert_cash_account(session, company, ledger_account="1931")
    await month.order(ended="rejected")
    await month.order(account=second, ended="cancelled")
    await month.order(ended="cancelled", signed=True)
    await month.order(ended="accepted", signed=True)
    await usage(month, payments_sent=2, accounts_used=1, remaining_payments=8)

  async def test_counts_a_payment_in_the_month_it_was_sent_not_the_month_it_was_drafted(
    self, month: PaymentsMonth, session: AsyncSession, company: UUID
  ) -> None:
    late = await month.order(created=datetime(2026, 10, 30, 8, tzinfo=UTC), sent=datetime(2026, 11, 2, 9, tzinfo=UTC))
    october = await month.order(created=datetime(2026, 10, 5, 8, tzinfo=UTC), sent=datetime(2026, 10, 31, 22, 30, tzinfo=UTC))
    await month.order(created=datetime(2026, 10, 29, 8, tzinfo=UTC), sent=None)
    assert [row.id for row in (await read_bank_payments_month(session, company, "2026-10")).sent] == [october]
    assert [row.id for row in (await read_bank_payments_month(session, company, "2026-11")).sent] == [late]
    await usage(month, "2026-11", period="2026-11", payments_sent=1, remaining_payments=BANK_PAYMENTS_INCLUDED_PER_MONTH - 1)

  async def test_reports_what_is_beyond_the_cap_with_nothing_remaining(self, month: PaymentsMonth, session: AsyncSession, company: UUID) -> None:
    await month.sent(11)
    for ledger_account in ("1931", "1932"):
      await month.order(account=await insert_cash_account(session, company, ledger_account=ledger_account))
    await usage(month, payments_sent=13, accounts_used=3, remaining_payments=0, extra_payments=3, extra_accounts=1)


class TestAllowance:
  async def test_uses_the_allowance_an_operator_set_instead_of_the_default(self, month: PaymentsMonth) -> None:
    await month.sent(12)
    await month.allow(40)
    await usage(month, payments_sent=12, included_payments=40, remaining_payments=28, extra_payments=0)

  async def test_takes_an_allowance_of_0_as_a_stop_not_as_the_default(self, month: PaymentsMonth) -> None:
    await month.allow(0)
    await usage(month, included_payments=0, remaining_payments=0)

  async def test_raises_when_the_allowance_cannot_be_read_so_the_cap_never_falls_back_silently(self, month: PaymentsMonth, session: AsyncSession) -> None:
    async with session.begin_nested() as broken:
      await session.execute(text("ALTER TABLE company_bank_payment_allowances RENAME COLUMN monthly_payments TO gone"))
      with pytest.raises(DBAPIError, match="monthly_payments"):
        await get_bank_payments_usage(session, month.company, "2026-10")
      await broken.rollback()


class TestPacks:
  async def test_adds_the_packs_to_the_default_and_to_an_operators_override(self) -> None:
    assert BANK_PAYMENTS_PER_PACK == 100
    assert allowance_of(None) == BankPaymentsAllowance(base=10, packs=0, included=10)
    assert allowance_of({"monthly_payments": None, "purchased_packs": 1}) == BankPaymentsAllowance(base=10, packs=1, included=110)
    assert allowance_of({"monthly_payments": 40, "purchased_packs": 2}) == BankPaymentsAllowance(base=40, packs=2, included=240)
    # An override of 0 stops the base, not what was bought.
    assert allowance_of({"monthly_payments": 0, "purchased_packs": 1}) == BankPaymentsAllowance(base=0, packs=1, included=100)

  async def test_reads_a_row_without_packs_as_none(self) -> None:
    assert allowance_of({"monthly_payments": 40}) == BankPaymentsAllowance(base=40, packs=0, included=40)

  async def test_reads_the_companys_row(self, month: PaymentsMonth, session: AsyncSession, company: UUID) -> None:
    await month.allow(None, purchased_packs=3)
    assert await read_bank_payments_allowance(session, company) == BankPaymentsAllowance(base=10, packs=3, included=310)

  async def test_counts_the_bought_payments_into_what_the_month_includes_and_what_remains(self, month: PaymentsMonth) -> None:
    await month.sent(57)
    await month.allow(None, purchased_packs=1)
    await usage(month, payments_sent=57, included_payments=110, remaining_payments=53, extra_payments=0)

  async def test_lets_a_signing_through_on_bought_payments_and_refuses_past_them(self, month: PaymentsMonth, session: AsyncSession, company: UUID) -> None:
    await month.sent(100)
    await month.allow(None, purchased_packs=1)
    assert await bank_payments_allowance_refusal(session, company, [uuid4() for _ in range(10)], "2026-10") is None
    refusal = await bank_payments_allowance_refusal(session, company, [uuid4() for _ in range(11)], "2026-10")
    assert refusal is not None
    assert refusal.code == "BANK_PAYMENTS_ALLOWANCE_EXCEEDED"
    assert {key: refusal.details[key] for key in ("used", "included", "remaining", "requested")} == {
      "used": 100,
      "included": 110,
      "remaining": 10,
      "requested": 11,
    }
