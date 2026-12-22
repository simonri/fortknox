"""lib/bookkeeping/__tests__/invoice-payment-lines.test.ts: the clearing verifikat of a customer-invoice payment matched
to a bank transaction (Dr 1930 / Cr 1510, the 3960/7960 kursdiff, the 3740 öresavrundning).

Every call names the settlement account, as the f55bc8614 tests do. The overpayment and fee accounts are passed as the keywords
`overpayment_account` / `fee_account`, the TS sixth and seventh arguments.
"""

import inspect
from collections.abc import Callable
from decimal import Decimal
from decimal import Decimal as D
from typing import Any, ClassVar

import pytest
from api.bookkeeping.invoice_entries import create_invoice_cash_entry, create_invoice_payment_journal_entry
from api.bookkeeping.invoice_payment_lines import MATCH_INVOICE_BOOKING_RATE_MISSING, InvoiceBookingRateMissingError, build_invoice_payment_clearing_lines
from api.common.error_messages import get_error_message
from api.money import js_round2, to_double
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs
from api.tests.port_manifest import behind_pin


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
    result = build_invoice_payment_clearing_lines(tx(1250), inv("SEK", None, 1250, 1250), "Inbetalning kundfaktura", None, "1930")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (1250, 1250, 0)
    assert len(result["lines"]) == 2
    assert matches(result["lines"][0], account_number="1930", debit_amount=1250, credit_amount=0)
    assert matches(result["lines"][1], account_number="1510", debit_amount=0, credit_amount=1250)

  def test_partial_payment_1930_equals_1510_equals_the_sek_received(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000), inv("SEK", None, 1020, 1250, 230), "Inbetalning kundfaktura", None, "1930")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (1000, 1000, 0)
    assert len(result["lines"]) == 2

  def test_expense_tx_treats_the_absolute_sek_value(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(-500), inv("SEK", None, 500, 500), "desc", None, "1930")
    assert (result["bankSek"], result["arSek"]) == (500, 500)


class TestCrossCurrency:
  def test_bank_received_more_sek_than_booked_gain_to_3960(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1100), inv("USD", 10, 100, 100), "Inbetalning kundfaktura", None, "1930")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (1100, 1000, -100)
    lines = result["lines"]
    assert len(lines) == 3
    assert matches(lines[0], account_number="1930", debit_amount=1100)
    assert matches(lines[1], account_number="1510", credit_amount=1000)
    assert matches(lines[2], account_number="3960", credit_amount=100, line_description="Valutakursvinst")
    assert balance_ore(lines) == 0

  def test_ambiguous_loss_is_treated_as_partial_and_defers_fx(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000), inv("USD", 10.5, 100, 100), "Inbetalning kundfaktura", None, "1930")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (1000, 1000, 0)
    assert len(result["lines"]) == 2

  def test_partial_cross_currency_with_paid_in_invoice_currency_posts_the_fx_line(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000), inv("USD", 9.3, 140, 140), "Inbetalning kundfaktura", 95.6938, "1930")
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
    result = build_invoice_payment_clearing_lines(tx(900), inv("USD", 9.3, 100, 100), "Inbetalning kundfaktura", 100, "1930")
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
    result = build_invoice_payment_clearing_lines(tx(230), inv("USD", 15.3, 140, 140), "Delbetalning kundfaktura", None, "1930")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (230, 230, 0)
    assert len(result["lines"]) == 2
    assert matches(result["lines"][0], account_number="1930", debit_amount=230)
    assert matches(result["lines"][1], account_number="1510", credit_amount=230)

  def test_exact_match_no_fx_line(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000), inv("USD", 10, 100, 100), "desc", None, "1930")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (1000, 1000, 0)
    assert len(result["lines"]) == 2

  def test_sub_ore_fx_diff_is_suppressed(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000), inv("USD", 10, 100.0001, 100.0001), "desc", None, "1930")
    assert abs(to_double(result["fxDiffSek"])) <= 0.005
    assert len(result["lines"]) == 2


class TestOresavrundning:
  def test_customer_paid_a_sub_krona_short_clears_1510_and_debits_3740(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000), inv("SEK", None, 1000.25, 1000.25), "Inbetalning kundfaktura", None, "1930")
    assert result["arSek"] == D("1000.25")
    assert result["oreRoundingSek"] == D("0.25")
    lines = result["lines"]
    assert len(lines) == 3
    assert account(lines, "1930")["debit_amount"] == 1000  # type: ignore[index]
    assert account(lines, "1510")["credit_amount"] == D("1000.25")  # type: ignore[index]
    assert account(lines, "3740")["debit_amount"] == D("0.25")  # type: ignore[index]
    assert balance_ore(lines) == 0

  def test_customer_paid_a_sub_krona_over_clears_1510_and_credits_3740(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000.25), inv("SEK", None, 1000, 1000), "Inbetalning kundfaktura", None, "1930")
    assert result["arSek"] == 1000
    assert result["oreRoundingSek"] == D("-0.25")
    assert account(result["lines"], "3740")["credit_amount"] == D("0.25")  # type: ignore[index]
    assert balance_ore(result["lines"]) == 0

  def test_a_shortfall_of_a_krona_or_more_stays_a_partial(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(600), inv("SEK", None, 1000, 1000), "Delbetalning kundfaktura", None, "1930")
    assert result["arSek"] == 600
    assert result["oreRoundingSek"] == 0
    assert len(result["lines"]) == 2


class TestSameCurrencyForeignUsd:
  def test_clears_1510_at_the_booking_rate_using_tx_amount_sek_for_the_bank_leg(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(100, 1100, "USD", 11), inv("USD", 10, 100, 100), "desc", None, "1930")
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
      build_invoice_payment_clearing_lines(_BANK_11496_70, _EUR_NO_RATE, "Inbetalning kundfaktura", None, "1930")

  def test_spot_rate_path_throws_too(self) -> None:
    with pytest.raises(InvoiceBookingRateMissingError):
      build_invoice_payment_clearing_lines(_BANK_11496_70, _EUR_NO_RATE, "Inbetalning kundfaktura", 1000, "1930")

  def test_carries_the_structured_code_and_the_offending_currency_and_rate(self) -> None:
    with pytest.raises(InvoiceBookingRateMissingError) as raised:
      build_invoice_payment_clearing_lines(_BANK_11496_70, _EUR_NO_RATE, "desc", None, "1930")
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
        build_invoice_payment_clearing_lines(_BANK_11496_70, {**_EUR_NO_RATE, "exchange_rate": rate}, "desc", None, "1930")

  def test_with_a_booking_rate_the_settlement_books_a_real_kursvinst(self) -> None:
    result = build_invoice_payment_clearing_lines(_BANK_11496_70, {**_EUR_NO_RATE, "exchange_rate": 11.3}, "Inbetalning kundfaktura", None, "1930")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (D("11496.7"), 11300, D("-196.7"))
    assert len(result["lines"]) == 3
    assert matches(result["lines"][2], account_number="3960", debit_amount=0, credit_amount=D("196.7"), line_description="Valutakursvinst")
    assert balance_ore(result["lines"]) == 0

  def test_with_a_booking_rate_above_the_settlement_rate_it_books_a_kursforlust(self) -> None:
    result = build_invoice_payment_clearing_lines(_BANK_11496_70, {**_EUR_NO_RATE, "exchange_rate": 11.6}, "Inbetalning kundfaktura", 1000, "1930")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (D("11496.7"), 11600, D("103.3"))
    assert matches(result["lines"][2], account_number="7960", debit_amount=D("103.3"), credit_amount=0, line_description="Valutakursförlust")
    assert balance_ore(result["lines"]) == 0

  def test_a_sek_invoice_with_no_exchange_rate_is_unaffected(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(11496.7), inv("SEK", None, 11496.7, 11496.7), "Inbetalning kundfaktura", None, "1930")
    assert result["arSek"] == D("11496.7")
    assert result["fxDiffSek"] == 0
    assert len(result["lines"]) == 2

  def test_a_sek_invoice_paid_from_a_foreign_account_needs_no_invoice_rate(self) -> None:
    result = build_invoice_payment_clearing_lines(
      tx(1000, 11496.7, "EUR", 11.4967), inv("SEK", None, 11496.7, 11496.7), "Inbetalning kundfaktura", None, "1930"
    )
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (D("11496.7"), D("11496.7"), 0)
    assert len(result["lines"]) == 2

  def test_a_same_currency_foreign_settlement_also_requires_the_booking_rate(self) -> None:
    with pytest.raises(InvoiceBookingRateMissingError):
      build_invoice_payment_clearing_lines(tx(1000, 11496.7, "EUR", 11.4967), dict(_EUR_NO_RATE), "Inbetalning kundfaktura", None, "1930")


class TestSameCurrencyForeignWithABookingRate:
  def test_clears_1510_at_the_booking_rate_and_books_the_kursvinst(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000, 11496.7, "EUR", 11.4967), inv("EUR", 11.3, 1000, 1000), "Inbetalning kundfaktura", None, "1930")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (D("11496.7"), 11300, D("-196.7"))
    lines = result["lines"]
    assert len(lines) == 3
    assert matches(lines[0], account_number="1930", debit_amount=D("11496.7"))
    assert matches(lines[1], account_number="1510", credit_amount=11300)
    assert matches(lines[2], account_number="3960", debit_amount=0, credit_amount=D("196.7"), line_description="Valutakursvinst")
    assert balance_ore(lines) == 0

  def test_books_the_kursforlust_when_the_booking_rate_was_higher(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000, 11496.7, "EUR", 11.4967), inv("EUR", 11.6, 1000, 1000), "Inbetalning kundfaktura", None, "1930")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (D("11496.7"), 11600, D("103.3"))
    assert matches(result["lines"][2], account_number="7960", debit_amount=D("103.3"), credit_amount=0, line_description="Valutakursförlust")
    assert balance_ore(result["lines"]) == 0

  def test_a_partial_same_currency_payment_credits_1510_proportionally(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(400, 4598.68, "EUR", 11.4967), inv("EUR", 11.3, 1000, 1000), "Delbetalning kundfaktura", None, "1930")
    assert (result["bankSek"], result["arSek"], result["fxDiffSek"]) == (D("4598.68"), 4520, D("-78.68"))
    assert len(result["lines"]) == 3
    assert matches(result["lines"][2], account_number="3960", credit_amount=D("78.68"))
    assert balance_ore(result["lines"]) == 0

  def test_no_fx_line_when_the_settlement_value_equals_the_booked_value(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1000, 11300, "EUR", 11.3), inv("EUR", 11.3, 1000, 1000), "Inbetalning kundfaktura", None, "1930")
    assert result["arSek"] == 11300
    assert result["fxDiffSek"] == 0
    assert len(result["lines"]) == 2


class TestPaymentAccount:
  def test_defaults_the_bank_leg_to_1930(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(1250), inv("SEK", None, 1250, 1250), "Inbetalning kundfaktura", None, "1930")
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


def rows(result: dict[str, Any]) -> list[list[Any]]:
  return [[line["account_number"], line["debit_amount"], line["credit_amount"]] for line in result["lines"]]


def net(lines: list[dict[str, Any]], number: str) -> Decimal:
  """`Math.round(sum(debit - credit) * 100) / 100` over the account's lines."""
  total = 0.0
  for line in lines:
    if line["account_number"] == number:
      total = total + to_double(line["debit_amount"]) - to_double(line["credit_amount"])
  return js_round2(total)


class TestOverpaymentAccount:
  """crm#253."""

  _INVOICE: ClassVar[dict[str, Any]] = inv("SEK", None, 337.5, 337.5)

  def test_3740_under_the_cap_1930_the_bank_1510_the_remaining_3740_the_kronutjamning(self) -> None:
    r = build_invoice_payment_clearing_lines(tx(340), self._INVOICE, "Inbetalning", None, "1930", overpayment_account="3740")
    assert rows(r) == [["1930", 340, 0], ["1510", 0, D("337.5")], ["3740", 0, D("2.5")]]
    assert r["overpaymentSek"] == D("2.5")
    assert r["lines"][2]["line_description"] == "Kronutjämning"

  def test_2420_takes_any_excess_as_an_advance_from_the_customer(self) -> None:
    r = build_invoice_payment_clearing_lines(tx(1337.5), self._INVOICE, "Inbetalning", None, "1930", overpayment_account="2420")
    assert rows(r) == [["1930", D("1337.5"), 0], ["1510", 0, D("337.5")], ["2420", 0, 1000]]

  def test_books_no_excess_line_for_3740_at_the_cap_without_an_account_or_under_a_krona(self) -> None:
    assert build_invoice_payment_clearing_lines(tx(347.5), self._INVOICE, "x", None, "1930", overpayment_account="3740")["overpaymentSek"] == 0
    assert build_invoice_payment_clearing_lines(tx(340), self._INVOICE, "x", None, "1930")["overpaymentSek"] == 0
    ore = build_invoice_payment_clearing_lines(tx(338), self._INVOICE, "x", None, "1930", overpayment_account="2420")
    assert ore["overpaymentSek"] == 0
    assert ore["oreRoundingSek"] == D("-0.5")


class TestFeeAccount:
  """crm#1364, faktureringsmetoden: the payment provider paid out the invoice net of its fee. 1510 clears in full, 1930
  takes the payout, 6570 the fee."""

  _INVOICE: ClassVar[dict[str, Any]] = inv("SEK", None, 34429.04, 34429.04)

  def test_1930_the_payout_1510_the_full_remaining_6570_the_fee(self) -> None:
    r = build_invoice_payment_clearing_lines(tx(33773.05), self._INVOICE, "Inbetalning", None, "1930", fee_account="6570")
    assert rows(r) == [["1930", D("33773.05"), 0], ["1510", 0, D("34429.04")], ["6570", D("655.99"), 0]]
    assert r["feeSek"] == D("655.99")
    assert r["lines"][2]["line_description"] == "Avgift betaltjänst"

  def test_stays_a_partial_without_the_account_at_the_cap_or_for_a_cross_currency_row(self) -> None:
    partial = build_invoice_payment_clearing_lines(tx(33773.05), self._INVOICE, "x", None, "1930")
    assert rows(partial) == [["1930", D("33773.05"), 0], ["1510", 0, D("33773.05")]]
    assert build_invoice_payment_clearing_lines(tx(30000), self._INVOICE, "x", None, "1930", fee_account="6570")["feeSek"] == 0
    foreign = build_invoice_payment_clearing_lines(tx(3000, 33773.05, "EUR", 11.26), self._INVOICE, "x", None, "1930", fee_account="6570")
    assert foreign["feeSek"] == 0


class TestCarriedSek:
  """crm#1553: öresavrundning the issue verifikat already booked. Total 17 176,25; the issue verifikat put 1510 at
  17 176 and Dr 3740 0,25."""

  _ROUNDED_DOWN: ClassVar[dict[str, Any]] = {**inv("SEK", None, 17176.25, 17176.25), "carried_sek": 17176}

  def test_the_rounded_payment_clears_what_1510_carries_and_books_no_second_3740(self) -> None:
    r = build_invoice_payment_clearing_lines(tx(17176), self._ROUNDED_DOWN, "Inbetalning", None, "1930")
    assert r["arSek"] == 17176
    assert r["oreRoundingSek"] == 0
    assert rows(r) == [["1930", 17176, 0], ["1510", 0, 17176]]

  def test_the_exact_total_3740_gives_back_the_ore_the_issue_verifikat_took(self) -> None:
    r = build_invoice_payment_clearing_lines(tx(17176.25), self._ROUNDED_DOWN, "Inbetalning", None, "1930")
    assert r["arSek"] == 17176
    assert net(r["lines"], "3740") == D("-0.25")

  def test_rounded_up_at_issue_the_rounded_payment_books_no_3740(self) -> None:
    rounded_up = {**inv("SEK", None, 3063.75, 3063.75), "carried_sek": 3064}
    r = build_invoice_payment_clearing_lines(tx(3064), rounded_up, "Inbetalning", None, "1930")
    assert r["arSek"] == 3064
    assert len(r["lines"]) == 2

  def test_a_part_payment_clears_its_own_kronor_the_gap_waits_for_the_settlement(self) -> None:
    part = build_invoice_payment_clearing_lines(tx(5000), self._ROUNDED_DOWN, "Inbetalning", None, "1930")
    assert part["arSek"] == 5000
    assert len(part["lines"]) == 2
    rest = build_invoice_payment_clearing_lines(
      tx(12176), {**self._ROUNDED_DOWN, "remaining_amount": 12176.25, "paid_amount": 5000, "carried_sek": 12176}, "Inbetalning", None, "1930"
    )
    assert rest["arSek"] == 12176
    assert len(rest["lines"]) == 2

  def test_an_overpayment_to_2420_1510_clears_what_it_carries_and_3740_returns_the_issue_ore(self) -> None:
    r = build_invoice_payment_clearing_lines(tx(17200), self._ROUNDED_DOWN, "Inbetalning", None, "1930", overpayment_account="2420")
    assert r["arSek"] == 17176
    assert r["overpaymentSek"] == D("23.75")
    assert net(r["lines"], "3740") == D("-0.25")
    assert sum((net(r["lines"], number) for number in ("1930", "1510", "2420", "3740")), D(0)) == 0

  def test_without_a_ledger_figure_or_a_gap_of_a_krona_or_more_nothing_changes(self) -> None:
    plain = build_invoice_payment_clearing_lines(tx(17176), {**self._ROUNDED_DOWN, "carried_sek": None}, "Inbetalning", None, "1930")
    assert plain["arSek"] == D("17176.25")
    assert net(plain["lines"], "3740") == D("0.25")
    far = build_invoice_payment_clearing_lines(tx(17176), {**self._ROUNDED_DOWN, "carried_sek": 17000}, "Inbetalning", None, "1930")
    assert far["arSek"] == D("17176.25")


class TestForeignFiguresOnThe1510Leg:
  """crm#1590."""

  def test_eur_invoice_settled_by_a_eur_row_1510_carries_the_eur_it_clears_the_bank_line_is_left_to_the_engine(self) -> None:
    result = build_invoice_payment_clearing_lines(
      tx(2200, 24470.6, "EUR", 11.123), inv("EUR", 11.1765, 2200, 2200), "Inbetalning kundfaktura 1001", None, "1940"
    )
    lines = result["lines"]
    assert lines[:2] == [
      {"account_number": "1940", "debit_amount": D("24470.6"), "credit_amount": 0, "line_description": "Inbetalning kundfaktura 1001"},
      {
        "account_number": "1510",
        "debit_amount": 0,
        "credit_amount": D("24588.3"),
        "line_description": "Inbetalning kundfaktura 1001",
        "currency": "EUR",
        "amount_in_currency": 2200,
        "exchange_rate": D("11.1765"),
      },
    ]
    assert len(lines) == 3
    assert matches(lines[2], account_number="7960", debit_amount=D("117.7"), credit_amount=0)
    assert "currency" not in lines[2]

  def test_cross_currency_with_paid_in_invoice_currency_1510_carries_those_units(self) -> None:
    result = build_invoice_payment_clearing_lines(tx(5000), inv("USD", 10, 1000, 1000), "x", 480, "1930")
    assert matches(result["lines"][1], account_number="1510", currency="USD", amount_in_currency=480)
    assert "currency" not in result["lines"][0]

  def test_fallback_full_clear_carries_the_remaining_a_deferred_partial_carries_nothing(self) -> None:
    full = build_invoice_payment_clearing_lines(tx(11000), inv("USD", 10, 1000, 1000), "x", None, "1930")
    assert matches(full["lines"][1], currency="USD", amount_in_currency=1000)
    deferred = build_invoice_payment_clearing_lines(tx(4000), inv("USD", 10, 1000, 1000), "x", None, "1930")
    assert "currency" not in deferred["lines"][1]
    assert "amount_in_currency" not in deferred["lines"][1]

  def test_sek_invoices_carry_no_currency_keys_from_a_sek_or_a_eur_account(self) -> None:
    sek = build_invoice_payment_clearing_lines(tx(1250), inv("SEK", None, 1250, 1250), "x", None, "1930")
    assert sek["lines"] == [
      {"account_number": "1930", "debit_amount": 1250, "credit_amount": 0, "line_description": "x"},
      {"account_number": "1510", "debit_amount": 0, "credit_amount": 1250, "line_description": "x"},
    ]
    from_eur = build_invoice_payment_clearing_lines(tx(100, 1150, "EUR", 11.5), inv("SEK", None, 1150, 1150), "x", None, "1940")
    assert "currency" not in from_eur["lines"][1]


ENTRIES_AT_PIN = behind_pin("files", "src/lib/bookkeeping/invoice-entries.ts", "the entry wrappers name their account (bookkeeping.delta.21)")


@pytest.mark.parametrize(
  ("builder", "account"),
  [
    (build_invoice_payment_clearing_lines, "payment_account"),
    pytest.param(create_invoice_payment_journal_entry, "settlement_account_number", marks=ENTRIES_AT_PIN),
    pytest.param(create_invoice_cash_entry, "settlement_account_number", marks=ENTRIES_AT_PIN),
  ],
)
def test_a_line_builder_is_told_its_account(builder: Callable[..., Any], account: str) -> None:
  """Accounted's scripts/checks/one-definition/payment-without-bank-row-account.mjs: a default would book on 1930 even
  when the company settles on another account."""
  assert inspect.signature(builder).parameters[account].default is inspect.Parameter.empty
