"""Port of src/lib/email/__tests__/reminder-templates.test.ts (at the f55bc8614 pin: the amounts only; the previous pin's
template cases are in test_mail_reminder_templates_bridge.py)."""

from decimal import Decimal

from api.mailer.reminder_templates import REMINDER_FEE_CURRENCY, ReminderAmounts, calculate_reminder_amounts


class TestReminderFeeCurrency:
  def test_quotes_the_statutory_fee_in_sek_lag_1981_739(self) -> None:
    assert REMINDER_FEE_CURRENCY == "SEK"


class TestCalculateReminderAmounts:
  def test_folds_the_fee_into_the_total_for_a_sek_invoice(self) -> None:
    assert calculate_reminder_amounts(invoice_total=10_000, interest_amount=86.3, reminder_fee=60, currency="SEK") == ReminderAmounts(
      currency="SEK", total_due=Decimal("10146.3"), fee_due_separately=Decimal(0)
    )

  def test_keeps_the_sek_fee_out_of_a_foreign_currency_total(self) -> None:
    assert calculate_reminder_amounts(invoice_total=1_000, interest_amount=10, reminder_fee=60, currency="EUR") == ReminderAmounts(
      currency="EUR", total_due=Decimal(1010), fee_due_separately=Decimal(60)
    )

  def test_treats_a_missing_currency_as_sek(self) -> None:
    assert calculate_reminder_amounts(invoice_total=100, interest_amount=0, reminder_fee=60, currency=None) == ReminderAmounts(
      currency="SEK", total_due=Decimal(160), fee_due_separately=Decimal(0)
    )

  def test_rounds_with_math_round_x_100_div_100_not_to_fixed(self) -> None:
    amounts = calculate_reminder_amounts(invoice_total=1_000.005, interest_amount=0.011, reminder_fee=0, currency="SEK")
    assert amounts.total_due == Decimal("1000.02")
