"""Port of src/lib/salary/__tests__/payout-date.test.ts (12 cases).

crm#1216: a salary run marked paid and booked days before its payment date posted a bank payout that had not happened,
with nothing asking first."""

from typing import Any

from api.salary.payout_date import is_payment_date_ahead, needs_future_payout_confirm, payment_date_ahead_refusal

TODAY = "2026-10-15"


class TestIsPaymentDateAhead:
  def test_is_true_for_a_payment_date_after_today(self) -> None:
    assert is_payment_date_ahead("2026-10-23", TODAY) is True
    assert is_payment_date_ahead("2026-10-16", TODAY) is True

  def test_is_false_on_the_payment_date_itself_and_after_it(self) -> None:
    assert is_payment_date_ahead("2026-10-15", TODAY) is False
    assert is_payment_date_ahead("2026-09-25", TODAY) is False

  def test_compares_across_a_month_and_a_year_boundary(self) -> None:
    assert is_payment_date_ahead("2027-01-02", "2026-12-31") is True
    assert is_payment_date_ahead("2026-12-31", "2027-01-02") is False

  def test_is_false_without_a_payment_date(self) -> None:
    assert is_payment_date_ahead(None, TODAY) is False
    assert is_payment_date_ahead("", TODAY) is False

  def test_defaults_to_the_stockholm_calendar_day(self) -> None:
    assert is_payment_date_ahead("1999-01-01") is False
    assert is_payment_date_ahead("2999-01-01") is True


class TestNeedsFuturePayoutConfirm:
  def test_asks_when_the_run_pays_out_and_the_payment_date_is_ahead(self) -> None:
    assert needs_future_payout_confirm("2026-10-23", False, TODAY) is True

  def test_goes_straight_on_once_the_payment_date_has_come(self) -> None:
    assert needs_future_payout_confirm("2026-10-15", False, TODAY) is False
    assert needs_future_payout_confirm("2026-10-01", False, TODAY) is False

  def test_never_asks_for_a_run_with_no_payout(self) -> None:
    assert needs_future_payout_confirm("2026-10-23", True, TODAY) is False


class TestPaymentDateAheadRefusal:
  """The server-side rule every door shares."""

  RUN: dict[str, Any] = {"payment_date": "2026-10-23", "total_net": 23000}

  def test_refuses_a_payout_ahead_of_its_payment_date_without_the_confirmation(self) -> None:
    assert payment_date_ahead_refusal(self.RUN, None, TODAY) == {
      "ok": False,
      "code": "SALARY_RUN_PAYMENT_DATE_AHEAD_UNCONFIRMED",
      "details": {"payment_date": "2026-10-23", "today": TODAY},
    }
    assert payment_date_ahead_refusal(self.RUN, False, TODAY) is not None

  def test_lets_a_confirmed_one_through(self) -> None:
    assert payment_date_ahead_refusal(self.RUN, True, TODAY) is None

  def test_lets_the_payment_date_itself_and_any_later_day_through(self) -> None:
    assert payment_date_ahead_refusal({**self.RUN, "payment_date": TODAY}, None, TODAY) is None
    assert payment_date_ahead_refusal(self.RUN, None, "2026-10-24") is None

  def test_never_refuses_a_run_with_nothing_paid_out(self) -> None:
    for total_net in (0, 0.004, None):
      assert payment_date_ahead_refusal({**self.RUN, "total_net": total_net}, None, TODAY) is None
