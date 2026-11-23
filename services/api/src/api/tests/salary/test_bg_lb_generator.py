"""Port of src/lib/salary/payment/__tests__/bg-lb-generator.test.ts (19 cases, plus the "Ogiltigt datum" guard
build-payment-file.test.ts asserted): the Bankgirot LB salary file, record by record at the positions the Bankgirot
manual numbers. Every number is invented."""

import re
from typing import Any

import pytest
from api.payment_files import service as payment_files
from api.salary.payment.bank_account import PayeeAccountError
from api.salary.payment.bg_lb_generator import PAYEE_NUMBER_MAX, generate_bg_lb, utbetalningsnummer

COMPANY: Any = {"name": "Acme AB", "senderBankgiro": "123-4567"}
OPTIONS: Any = {"paymentDate": "2026-04-25", "periodLabel": "2026-04"}
ANNA = {"name": "Anna Andersson", "clearingNumber": "6000", "bankAccountNumber": "1234567", "payeeNumber": 1, "netSalary": 25000}
BO = {"name": "Bo Bergström", "clearingNumber": "6000", "bankAccountNumber": "7654321", "payeeNumber": 2, "netSalary": 30500.5}


def lines(content: str) -> list[str]:
  return [line for line in content.split("\r\n") if line]


def pos(line: str, start: int, end: int) -> str:
  """1-based inclusive positions, as the Bankgirot manual numbers them."""
  return line[start - 1 : end]


def generate(employees: list[dict[str, Any]], options: Any = OPTIONS, company: Any = COMPANY) -> dict[str, Any]:
  return generate_bg_lb(company, employees, options)


class TestUtbetalningsnummer:
  def test_is_the_base_zero_filled_to_five_digits_plus_a_luhn_check_digit(self) -> None:
    assert utbetalningsnummer(1) == "000018"
    assert len(utbetalningsnummer(12)) == 6
    assert len(utbetalningsnummer(PAYEE_NUMBER_MAX)) == 6
    for n in (1, 12, 345, 99999):
      assert payment_files.luhn_validate(utbetalningsnummer(n)) is True

  @pytest.mark.parametrize("n", [0, -1, 1.5, 100000, float("nan")])
  def test_is_never_all_zeros_and_refuses_anything_outside_1_99999(self, n: float) -> None:
    with pytest.raises(ValueError, match="heltal mellan 1 och 99999"):
      utbetalningsnummer(n)


class TestGenerateBgLb:
  def test_writes_an_opening_record_a_tk40_tk14_pair_per_employee_and_a_closing_record(self) -> None:
    result = generate([ANNA, BO])
    rows = lines(result["content"])
    assert len(rows) == 6
    assert [r[:2] for r in rows] == ["11", "40", "14", "40", "14", "29"]
    assert result["recordCount"] == 2
    assert result["totalAmount"] == 55500.5
    assert result["filename"] == "bg_lb_lon_2026-04.txt"
    assert result["content"].endswith("\r\n")

  def test_writes_records_exactly_80_characters_wide(self) -> None:
    for line in lines(generate([ANNA, BO])["content"]):
      assert len(line) == 80

  def test_tk11_sender_bankgiro_write_date_product_payment_date_sek(self) -> None:
    opening = lines(generate([ANNA])["content"])[0]
    assert pos(opening, 1, 2) == "11"
    assert pos(opening, 3, 12) == "0001234567"
    assert re.fullmatch(r"\d{6}", pos(opening, 13, 18))
    assert pos(opening, 19, 40) == "LEVERANTÖRSBETALNINGAR"
    assert pos(opening, 41, 46) == "260425"
    assert pos(opening, 47, 59) == " " * 13
    assert pos(opening, 60, 62) == "SEK"
    assert pos(opening, 63, 80) == " " * 18

  def test_tk40_utbetalningsnummer_clearing_12_wide_account_statement_text_code_l(self) -> None:
    account = lines(generate([ANNA])["content"])[1]
    assert pos(account, 1, 2) == "40"
    assert pos(account, 3, 6) == "0000"
    assert pos(account, 7, 12) == "000018"
    assert pos(account, 13, 16) == "6000"
    assert pos(account, 17, 28) == "000001234567"
    assert pos(account, 29, 40) == "Lön 2026-04 "
    assert pos(account, 41, 41) == "L"
    assert pos(account, 42, 80) == " " * 39

  def test_tk14_utbetalningsnummer_reference_amount_in_ore_date_payee_name(self) -> None:
    payment = lines(generate([{**ANNA, "netSalary": 12345.67}])["content"])[2]
    assert pos(payment, 1, 2) == "14"
    assert pos(payment, 3, 12) == "0000000018"
    assert pos(payment, 13, 37) == "Lön 2026-04".ljust(25)
    assert pos(payment, 38, 49) == "000001234567"  # 12345.67 SEK = 1234567 öre
    assert pos(payment, 50, 55) == "260425"
    assert pos(payment, 56, 60) == " " * 5
    assert pos(payment, 61, 80) == "Anna Andersson".ljust(20)

  def test_tk29_counts_payment_records_only_and_the_total(self) -> None:
    closing = lines(generate([ANNA, {**BO, "netSalary": 250.5}])["content"])[-1]
    assert pos(closing, 1, 2) == "29"
    assert pos(closing, 3, 12) == "0001234567"
    assert pos(closing, 13, 20) == "00000002"
    assert pos(closing, 21, 32) == "000002525050"  # 25000 + 250.50 SEK = 2525050 öre
    assert pos(closing, 33, 33) == " "
    assert pos(closing, 34, 80) == " " * 47

  def test_ties_each_tk40_to_its_tk14_with_the_same_utbetalningsnummer(self) -> None:
    rows = lines(generate([ANNA, {**BO, "payeeNumber": 345}])["content"])
    first = pos(rows[1], 7, 12)
    second = pos(rows[3], 7, 12)
    assert pos(rows[2], 3, 12) == first.rjust(10, "0")
    assert pos(rows[4], 3, 12) == second.rjust(10, "0")
    assert first != second
    assert payment_files.luhn_validate(first) is True
    assert payment_files.luhn_validate(second) is True

  def test_handles_5_digit_swedbank_clearings_by_shifting_the_5th_digit_into_the_account(self) -> None:
    account = lines(generate([{**ANNA, "name": "Swedbank", "clearingNumber": "83271", "bankAccountNumber": "123456789"}])["content"])[1]
    assert pos(account, 13, 16) == "8327"
    assert pos(account, 17, 28) == "001123456789"

  def test_carries_a_5_digit_clearing_with_a_10_digit_account_in_the_12_wide_tk40_field(self) -> None:
    # The support-ticket shape (crm#174), with an invented number.
    sara = {**ANNA, "name": "Sara Svensson", "clearingNumber": "8327-9", "bankAccountNumber": "9612345678", "payeeNumber": 7}
    result = generate([ANNA, sara])
    rows = lines(result["content"])
    assert result["recordCount"] == 2
    assert pos(rows[3], 13, 16) == "8327"
    assert pos(rows[3], 17, 28) == "099612345678"
    for line in rows:
      assert len(line) == 80

  def test_refuses_two_employees_with_the_same_utbetalningsnummer_by_name(self) -> None:
    with pytest.raises(ValueError, match="Anna Andersson, Bo Bergström: samma utbetalningsnummer i LB-filen"):
      generate([ANNA, {**BO, "payeeNumber": ANNA["payeeNumber"]}])

  @pytest.mark.parametrize("payee_number", [0, 100000, 2.5])
  def test_refuses_an_employee_without_a_usable_specification_number_by_name_and_without_numbers(self, payee_number: float) -> None:
    with pytest.raises(ValueError) as caught:
      generate([{**ANNA, "payeeNumber": payee_number}])
    assert "Anna Andersson: saknar ett giltigt specifikationsnummer" in str(caught.value)
    assert "1234567" not in str(caught.value)

  def test_rejects_invalid_bankgiro_number(self) -> None:
    with pytest.raises(ValueError, match="Ogiltigt bankgironummer"):
      generate([], company={**COMPANY, "senderBankgiro": "invalid"})

  def test_rejects_a_payment_date_that_is_not_iso_with_the_swedish_message(self) -> None:
    with pytest.raises(ValueError, match=r"^Ogiltigt datum: 24/4 2026$"):
      generate([ANNA], options={**OPTIONS, "paymentDate": "24/4 2026"})

  def test_rejects_5_digit_clearing_not_starting_with_8_by_name(self) -> None:
    bad = {**ANNA, "name": "X", "clearingNumber": "90001"}
    with pytest.raises(PayeeAccountError) as caught:
      generate([bad])
    assert re.search(r"X: clearingnumret är ogiltigt", str(caught.value))
    assert not re.search(r"90001|1234567", str(caught.value))

  def test_skips_employees_with_zero_or_negative_net_salary(self) -> None:
    result = generate([ANNA, {**BO, "netSalary": 0}, {**BO, "payeeNumber": 3, "bankAccountNumber": "1111111", "netSalary": -500}])
    assert result["recordCount"] == 1
    assert result["totalAmount"] == 25000
    assert len(lines(result["content"])) == 4

  def test_encodes_the_payment_date_as_yymmdd_on_the_opening_and_payment_records(self) -> None:
    rows = lines(generate([ANNA], {**OPTIONS, "paymentDate": "2026-12-31"})["content"])
    assert pos(rows[0], 41, 46) == "261231"
    assert pos(rows[2], 50, 55) == "261231"

  def test_truncates_an_over_long_employee_name_to_the_20_char_sender_information_field(self) -> None:
    payment = lines(generate([{**ANNA, "name": "A" * 50}])["content"])[2]
    assert pos(payment, 61, 80) == "A" * 20
    assert len(payment) == 80

  def test_preserves_swedish_characters_in_the_payee_name(self) -> None:
    payment = lines(generate([{**ANNA, "name": "Åke Östberg"}])["content"])[2]
    assert pos(payment, 61, 80).rstrip(" ") == "Åke Östberg"
