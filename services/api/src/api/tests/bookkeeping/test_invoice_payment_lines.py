"""lib/bookkeeping/__tests__/invoice-payment-lines.test.ts: the clearing verifikat of a customer-invoice payment matched
to a bank transaction (Dr 1930 / Cr 1510, the 3960/7960 kursdiff, the 3740 öresavrundning)."""

from decimal import Decimal as D
from typing import Any

import pytest
from api.bookkeeping.invoice_payment_lines import MATCH_INVOICE_BOOKING_RATE_MISSING, InvoiceBookingRateMissingError, build_invoice_payment_clearing_lines
from api.common.error_messages import get_error_message
from api.money import to_double
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_currency_owner_stubs(monkeypatch)


def tx(amount: Any, amount_sek: Any = None, currency: str = "SEK", exchange_rate: Any = None) -> dict[str, Any]:
  return {"amount": amount, "amount_sek": amount_sek, "currency": currency, "exchange_rate": exchange_rate}


def inv(currency: str, exchange_rate: Any, remaining_amount: Any, total: Any, paid_amount: Any = 0) -> dict[str, Any]:
  return {"currency": currency, "exchange_rate": exchange_rate, "remaining_amount": remaining_amount, "total": total, "paid_amount": paid_amount}


def matches(line: dict[str, Any], **expected: Any) -> bool:
  return all(line.get(key) == value for key, value in expected.items())


def balance_ore(lines: list[dict[str, Any]]) -> int:
  """`Math.round((debit - credit) * 100)` over the lines."""
  debit = credit = 0.0
  for line in lines:
    debit = debit + to_double(line["debit_amount"])
    credit = credit + to_double(line["credit_amount"])
  return round((debit - credit) * 100)


def gap(lines: list[dict[str, Any]]) -> float:
  debit = credit = 0.0
  for line in lines:
    debit = debit + to_double(line["debit_amount"])
    credit = credit + to_double(line["credit_amount"])
  return abs(debit - credit)


def account(lines: list[dict[str, Any]], number: str) -> dict[str, Any] | None:
  return next((line for line in lines if line["account_number"] == number), None)


class TestSameCurrencySek:
  def test_full_payment_1930_equals_1510_equals_tx_amount(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1250), inv("SEK", None, 1250, 1250), "Inbetalning kundfaktura")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (1250, 1250, 0)
    assert len(result["lines"]) == 2
    assert matches(result["lines"][0], account_number="1930", debit_amount=1250, credit_amount=0)
    assert matches(result["lines"][1], account_number="1510", debit_amount=0, credit_amount=1250)

  def test_partial_payment_1930_equals_1510_equals_the_sek_received(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000), inv("SEK", None, 1020, 1250, 230), "Inbetalning kundfaktura")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (1000, 1000, 0)
    assert len(result["lines"]) == 2

  def test_expense_tx_treats_the_absolute_sek_value(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(-500), inv("SEK", None, 500, 500), "desc")
    assert (result["bankSek"], result["arSek"]) == (500, 500)


class TestCrossCurrency:
  def test_bank_received_more_sek_than_booked_gain_to_3960(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1100), inv("USD", 10, 100, 100), "Inbetalning kundfaktura")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (1100, 1000, -100)
    lines = result["lines"]
    assert len(lines) == 3
    assert matches(lines[0], account_number="1930", debit_amount=1100)
    assert matches(lines[1], account_number="1510", credit_amount=1000)
    assert matches(lines[2], account_number="3960", credit_amount=100, line_description="Valutakursvinst")
    assert balance_ore(lines) == 0

  def test_ambiguous_loss_is_treated_as_partial_and_defers_fx(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000), inv("USD", 10.5, 100, 100), "Inbetalning kundfaktura")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (1000, 1000, 0)
    assert len(result["lines"]) == 2

  def test_partial_cross_currency_with_paid_in_invoice_currency_posts_the_fx_line(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000), inv("USD", 9.3, 140, 140), "Inbetalning kundfaktura", 95.6938)
    assert result["bankSek"] == 1000
    assert abs(to_double(result["arSek"]) - 889.95) < 0.05
    assert abs(to_double(result["fxDiffSek"]) + 110.05) < 0.05
    lines = result["lines"]
    assert len(lines) == 3
    assert matches(lines[0], account_number="1930", debit_amount=1000)
    assert matches(lines[1], account_number="1510")
    assert matches(lines[2], account_number="3960", line_description="Valutakursvinst")
    assert gap(lines) <= 0.005

  def test_cross_currency_with_paid_in_invoice_currency_bank_below_booked_loss_to_7960(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(900), inv("USD", 9.3, 100, 100), "Inbetalning kundfaktura", 100)
    assert result["bankSek"] == 900
    assert abs(to_double(result["arSek"]) - 930) < 0.005
    assert abs(to_double(result["fxDiffSek"]) - 30) < 0.005
    lines = result["lines"]
    assert len(lines) == 3
    assert matches(lines[0], account_number="1930", debit_amount=900)
    assert matches(lines[1], account_number="1510", credit_amount=930)
    assert matches(lines[2], account_number="7960", debit_amount=30, line_description="Valutakursförlust")
    assert gap(lines) <= 0.005

  def test_partial_cross_currency_payment_defers_fx(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(230), inv("USD", 15.3, 140, 140), "Delbetalning kundfaktura")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (230, 230, 0)
    assert len(result["lines"]) == 2
    assert matches(result["lines"][0], account_number="1930", debit_amount=230)
    assert matches(result["lines"][1], account_number="1510", credit_amount=230)

  def test_exact_match_no_fx_line(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000), inv("USD", 10, 100, 100), "desc")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (1000, 1000, 0)
    assert len(result["lines"]) == 2

  def test_sub_ore_fx_diff_is_suppressed(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000), inv("USD", 10, 100.0001, 100.0001), "desc")
    assert abs(to_double(result["fxDiffSek"])) <= 0.005
    assert len(result["lines"]) == 2


class TestOresavrundning:
  def test_customer_paid_a_sub_krona_short_clears_1510_and_debits_3740(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000), inv("SEK", None, 1000.25, 1000.25), "Inbetalning kundfaktura")
    assert result["arSek"] == D("1000.25")
    assert result["oreRoundingSek"] == D("0.25")
    lines = result["lines"]
    assert len(lines) == 3
    assert account(lines, "1930")["debit_amount"] == 1000  # type: ignore[index]
    assert account(lines, "1510")["credit_amount"] == D("1000.25")  # type: ignore[index]
    assert account(lines, "3740")["debit_amount"] == D("0.25")  # type: ignore[index]
    assert balance_ore(lines) == 0

  def test_customer_paid_a_sub_krona_over_clears_1510_and_credits_3740(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000.25), inv("SEK", None, 1000, 1000), "Inbetalning kundfaktura")
    assert result["arSek"] == 1000
    assert result["oreRoundingSek"] == D("-0.25")
    assert account(result["lines"], "3740")["credit_amount"] == D("0.25")  # type: ignore[index]
    assert balance_ore(result["lines"]) == 0

  def test_a_shortfall_of_a_krona_or_more_stays_a_partial(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(600), inv("SEK", None, 1000, 1000), "Delbetalning kundfaktura")
    assert result["arSek"] == 600
    assert result["oreRoundingSek"] == 0
    assert len(result["lines"]) == 2


class TestSameCurrencyForeignUsd:
  def test_clears_1510_at_the_booking_rate_using_tx_amount_sek_for_the_bank_leg(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(100, 1100, "USD", 11), inv("USD", 10, 100, 100), "desc")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (1100, 1000, -100)
    lines = result["lines"]
    assert len(lines) == 3
    assert matches(lines[0], account_number="1930", debit_amount=1100)
    assert matches(lines[1], account_number="1510", credit_amount=1000)
    assert matches(lines[2], account_number="3960", credit_amount=100, line_description="Valutakursvinst")
    assert balance_ore(lines) == 0


_EUR_NO_RATE = inv("EUR", None, 1000, 1000)
_BANK_11496_70 = tx(11496.7)


class TestMissingInvoiceBookingRate:
  def test_fallback_path_throws_instead_of_booking_a_phantom_gain(self) -> None:
    with pytest.raises(InvoiceBookingRateMissingError):
      build_invoice_payment_clearing_lines(_BANK_11496_70, _EUR_NO_RATE, "Inbetalning kundfaktura")

  def test_spot_rate_path_throws_too(self) -> None:
    with pytest.raises(InvoiceBookingRateMissingError):
      build_invoice_payment_clearing_lines(_BANK_11496_70, _EUR_NO_RATE, "Inbetalning kundfaktura", 1000)

  def test_carries_the_structured_code_and_the_offending_currency_and_rate(self) -> None:
    with pytest.raises(InvoiceBookingRateMissingError) as raised:
      build_invoice_payment_clearing_lines(_BANK_11496_70, _EUR_NO_RATE, "desc")
    assert raised.value.code == MATCH_INVOICE_BOOKING_RATE_MISSING
    assert raised.value.invoice_currency == "EUR"
    assert raised.value.exchange_rate is None

  def test_resolves_to_the_actionable_swedish_message(self) -> None:
    message = get_error_message(InvoiceBookingRateMissingError("EUR", None))
    assert "växelkurs" in message  # type: ignore[operator]
    assert "exchange rate" not in message  # type: ignore[operator]

  def test_a_zero_or_absurd_rate_is_as_unusable_as_null(self) -> None:
    for rate in (0, -9.3, 1e6):
      with pytest.raises(InvoiceBookingRateMissingError):
        build_invoice_payment_clearing_lines(_BANK_11496_70, {**_EUR_NO_RATE, "exchange_rate": rate}, "desc")

  def test_with_a_booking_rate_the_settlement_books_a_real_kursvinst(self) -> None:
    result = build_invoice_payment_clearing_lines(_BANK_11496_70, {**_EUR_NO_RATE, "exchange_rate": 11.3}, "Inbetalning kundfaktura")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (D("11496.7"), 11300, D("-196.7"))
    assert len(result["lines"]) == 3
    assert matches(result["lines"][2], account_number="3960", debit_amount=0, credit_amount=D("196.7"), line_description="Valutakursvinst")
    assert balance_ore(result["lines"]) == 0

  def test_with_a_booking_rate_above_the_settlement_rate_it_books_a_kursforlust(self) -> None:
    result = build_invoice_payment_clearing_lines(_BANK_11496_70, {**_EUR_NO_RATE, "exchange_rate": 11.6}, "Inbetalning kundfaktura", 1000)
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (D("11496.7"), 11600, D("103.3"))
    assert matches(result["lines"][2], account_number="7960", debit_amount=D("103.3"), credit_amount=0, line_description="Valutakursförlust")
    assert balance_ore(result["lines"]) == 0

  def test_a_sek_invoice_with_no_exchange_rate_is_unaffected(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(11496.7), inv("SEK", None, 11496.7, 11496.7), "Inbetalning kundfaktura")
    assert result["arSek"] == D("11496.7")
    assert result["fxDiffSek"] == 0
    assert len(result["lines"]) == 2

  def test_a_sek_invoice_paid_from_a_foreign_account_needs_no_invoice_rate(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000, 11496.7, "EUR", 11.4967), inv("SEK", None, 11496.7, 11496.7), "Inbetalning kundfaktura")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (D("11496.7"), D("11496.7"), 0)
    assert len(result["lines"]) == 2

  def test_a_same_currency_foreign_settlement_also_requires_the_booking_rate(self) -> None:
    with pytest.raises(InvoiceBookingRateMissingError):
      build_invoice_payment_clearing_lines(tx(1000, 11496.7, "EUR", 11.4967), dict(_EUR_NO_RATE), "Inbetalning kundfaktura")


class TestSameCurrencyForeignWithABookingRate:
  def test_clears_1510_at_the_booking_rate_and_books_the_kursvinst(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000, 11496.7, "EUR", 11.4967), inv("EUR", 11.3, 1000, 1000), "Inbetalning kundfaktura")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (D("11496.7"), 11300, D("-196.7"))
    lines = result["lines"]
    assert len(lines) == 3
    assert matches(lines[0], account_number="1930", debit_amount=D("11496.7"))
    assert matches(lines[1], account_number="1510", credit_amount=11300)
    assert matches(lines[2], account_number="3960", debit_amount=0, credit_amount=D("196.7"), line_description="Valutakursvinst")
    assert balance_ore(lines) == 0

  def test_books_the_kursforlust_when_the_booking_rate_was_higher(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000, 11496.7, "EUR", 11.4967), inv("EUR", 11.6, 1000, 1000), "Inbetalning kundfaktura")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (D("11496.7"), 11600, D("103.3"))
    assert matches(result["lines"][2], account_number="7960", debit_amount=D("103.3"), credit_amount=0, line_description="Valutakursförlust")
    assert balance_ore(result["lines"]) == 0

  def test_a_partial_same_currency_payment_credits_1510_proportionally(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(400, 4598.68, "EUR", 11.4967), inv("EUR", 11.3, 1000, 1000), "Delbetalning kundfaktura")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (D("4598.68"), 4520, D("-78.68"))
    assert len(result["lines"]) == 3
    assert matches(result["lines"][2], account_number="3960", credit_amount=D("78.68"))
    assert balance_ore(result["lines"]) == 0

  def test_no_fx_line_when_the_settlement_value_equals_the_booked_value(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000, 11300, "EUR", 11.3), inv("EUR", 11.3, 1000, 1000), "Inbetalning kundfaktura")
    assert result["arSek"] == 11300
    assert result["fxDiffSek"] == 0
    assert len(result["lines"]) == 2


class TestPaymentAccount:
  def test_defaults_the_bank_leg_to_1930(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1250), inv("SEK", None, 1250, 1250), "Inbetalning kundfaktura")
    assert matches(result["lines"][0], account_number="1930", debit_amount=1250)

  def test_books_the_bank_leg_to_the_resolved_account(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1250), inv("SEK", None, 1250, 1250), "Inbetalning kundfaktura", None, "1940")
    assert matches(result["lines"][0], account_number="1940", debit_amount=1250)
    assert matches(result["lines"][1], account_number="1510", credit_amount=1250)

  def test_a_non_1930_payment_account_does_not_affect_the_fx_line(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1100), inv("USD", 10, 100, 100), "desc", 100, "1940")
    assert matches(result["lines"][0], account_number="1940", debit_amount=1100)
    assert matches(account(result["lines"], "3960"), credit_amount=100)  # type: ignore[arg-type]

  def test_a_non_1930_payment_account_does_not_affect_the_3740_line(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000), inv("SEK", None, 1000.25, 1000.25), "Inbetalning kundfaktura", None, "1940")
    lines = result["lines"]
    assert account(lines, "1940")["debit_amount"] == 1000  # type: ignore[index]
    assert account(lines, "1930") is None
    assert account(lines, "1510")["credit_amount"] == D("1000.25")  # type: ignore[index]
    assert account(lines, "3740")["debit_amount"] == D("0.25")  # type: ignore[index]
    assert balance_ore(lines) == 0
